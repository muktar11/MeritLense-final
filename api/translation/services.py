import hashlib
import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from html import unescape

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory, AuditLogSeverity
from api.interviews.models import InterviewRubric
from api.questions.skill_tags import normalize_skill_code, normalize_skill_tag
from api.sessions.models import CandidateResponse
from api.storage.services import enqueue_background_job

from .models import (
    AIProcessingJob,
    CandidateResponseInterpretation,
    CandidateResponseTranslation,
    EvaluationInputArtifact,
    IndicatorPhraseTranslation,
)


class AIProcessingError(Exception):
    def __init__(self, message, *, code="ai_processing_error", metadata=None):
        super().__init__(message)
        self.code = code
        self.metadata = metadata or {}


class AIProcessingConfigurationError(AIProcessingError):
    pass


class UnsupportedAIOutputError(AIProcessingError):
    pass


LANGUAGE_NORMALIZATION_MAP = {
    "EN": "en",
    "EN-US": "en",
    "EN-GB": "en",
    "ENGLISH": "en",
    "ES": "es",
    "ES-ES": "es",
    "SPANISH": "es",
    "FR": "fr",
    "FR-FR": "fr",
    "FRENCH": "fr",
    "AR": "ar",
    "AR-SA": "ar",
    "ARABIC": "ar",
    "DE": "de",
    "DE-DE": "de",
    "GERMAN": "de",
    "ZH": "zh",
    "ZH-CN": "zh",
    "CHINESE": "zh",
}

PROHIBITED_INTERPRETATION_FIELDS = {
    "score",
    "question_score",
    "normalized_score",
    "ai_score",
    "final_score",
    "final_decision",
    "pass",
    "fail",
    "suitable",
    "not_suitable",
    "hire",
    "reject",
    "recommendation",
    "ranking",
}

LEGAL_DISCLAIMER_TEXT = (
    "AI outputs are advisory extraction artifacts only and never constitute employment decisions."
)


def normalize_language_code(value):
    normalized = (value or "").strip().upper()
    if not normalized:
        return ""
    if normalized in LANGUAGE_NORMALIZATION_MAP:
        return LANGUAGE_NORMALIZATION_MAP[normalized]
    if "-" in normalized:
        return normalized.split("-", 1)[0].lower()
    return normalized.lower()


def sanitize_list(value):
    if not isinstance(value, list):
        return []
    items = []
    for item in value:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            items.append(text)
    return items


def parse_confidence_score(value):
    if value in (None, ""):
        return None
    try:
        score = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if score < Decimal("0"):
        score = Decimal("0")
    if score > Decimal("1"):
        score = Decimal("1")
    return score.quantize(Decimal("0.001"))


def _indicator_key(value):
    return " ".join(str(value or "").strip().lower().split())


def parse_indicator_observations(value):
    """Structured indicator observations from the interpreter; malformed
    entries are dropped, fields normalized. Policy is applied separately."""
    if not isinstance(value, list):
        return []
    observations = []
    for item in value:
        if not isinstance(item, dict) or not str(item.get("indicator_id") or "").strip():
            continue
        uncertain = item.get("uncertain")
        observations.append({
            "indicator_id": str(item.get("indicator_id")).strip(),
            "polarity": str(item.get("polarity") or "").strip().lower(),
            "attribution": str(item.get("attribution") or "").strip().lower(),
            "quote": str(item.get("quote") or "").strip(),
            "source_language": str(item.get("source_language") or "").strip().lower(),
            "uncertain": uncertain is True or str(uncertain).strip().lower() == "true",
        })
    return observations


def parse_condition_findings(value):
    """Conditional Must Include indicators the interpreter says are
    established, with the basis and the words that establish them."""
    if not isinstance(value, list):
        return []
    findings = []
    for item in value:
        if not isinstance(item, dict) or not str(item.get("indicator_id") or "").strip():
            continue
        findings.append({
            "indicator_id": str(item.get("indicator_id")).strip(),
            "basis": str(item.get("basis") or "").strip().lower(),
            "quote": str(item.get("quote") or "").strip(),
        })
    return findings


class GoogleTranslationProvider:
    def __init__(self):
        self.provider = settings.TRANSLATION_PROVIDER
        self.api_url = settings.TRANSLATION_API_URL
        self.api_key = settings.GOOGLE_TRANSLATE_API_KEY
        self.timeout_seconds = settings.TRANSLATION_TIMEOUT_SECONDS
        self.project_id = settings.GOOGLE_TRANSLATE_PROJECT_ID

    @property
    def is_configured(self):
        return bool(self.api_url and self.api_key)

    def translate(self, *, text, source_language="", target_language="en"):
        if not self.is_configured:
            raise AIProcessingConfigurationError(
                "Translation provider is not configured",
                code="translation_not_configured",
            )

        payload = {
            "q": text,
            "target": target_language,
            "format": "text",
        }
        if source_language:
            payload["source"] = source_language

        params = {"key": self.api_key}
        if self.project_id:
            params["project"] = self.project_id

        try:
            response = requests.post(
                self.api_url,
                params=params,
                json=payload,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except requests.Timeout as exc:
            raise AIProcessingError(
                "Translation provider timed out",
                code="translation_timeout",
            ) from exc
        except requests.RequestException as exc:
            status_code = getattr(exc.response, "status_code", None)
            raise AIProcessingError(
                "Translation provider request failed",
                code="translation_request_failed",
                metadata={"status_code": status_code},
            ) from exc

        body = response.json()
        translations = (((body or {}).get("data") or {}).get("translations") or [])
        if not translations:
            raise AIProcessingError(
                "Translation provider returned no translation",
                code="translation_empty_response",
            )
        translation = translations[0]
        translated_text = unescape((translation.get("translatedText") or "").strip())
        if not translated_text:
            raise AIProcessingError(
                "Translation provider returned an empty translation",
                code="translation_empty_text",
            )
        return {
            "provider": self.provider,
            "provider_model": translation.get("model") or "google-translate-v2",
            "translated_text": translated_text,
            "source_language": translation.get("detectedSourceLanguage") or source_language,
            "target_language": target_language,
            "metadata": {
                "request_id": response.headers.get("x-request-id", ""),
                "project_id_present": bool(self.project_id),
            },
        }


class OpenAIInterpretationProvider:
    def __init__(self):
        self.provider = "OPENAI"
        self.api_url = settings.OPENAI_INTERPRETATION_API_URL
        self.api_key = settings.OPENAI_API_KEY
        self.model = settings.OPENAI_INTERPRETATION_MODEL
        self.timeout_seconds = settings.AI_INTERPRETATION_TIMEOUT_SECONDS

    @property
    def is_configured(self):
        return bool(self.api_url and self.api_key and self.model)

    def interpret(self, *, prompt):
        if not self.is_configured:
            raise AIProcessingConfigurationError(
                "OpenAI interpretation provider is not configured",
                code="interpretation_not_configured",
            )

        payload = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": "You extract structured interview signals only and respond with valid JSON.",
                },
                {
                    "role": "user",
                    "content": prompt,
                },
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            response = requests.post(
                self.api_url,
                headers=headers,
                json=payload,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except requests.Timeout as exc:
            raise AIProcessingError(
                "Interpretation provider timed out",
                code="interpretation_timeout",
            ) from exc
        except requests.RequestException as exc:
            status_code = getattr(exc.response, "status_code", None)
            raise AIProcessingError(
                "Interpretation provider request failed",
                code="interpretation_request_failed",
                metadata={"status_code": status_code},
            ) from exc

        body = response.json()
        choices = body.get("choices") or []
        if not choices:
            raise AIProcessingError(
                "Interpretation provider returned no choices",
                code="interpretation_empty_response",
            )
        message = (choices[0] or {}).get("message") or {}
        content = message.get("content") or "{}"
        return {
            "provider": self.provider,
            "model": body.get("model") or self.model,
            "raw_content": content,
            "metadata": {
                "request_id": response.headers.get("x-request-id", ""),
                "finish_reason": (choices[0] or {}).get("finish_reason"),
                "usage": body.get("usage") or {},
            },
        }


class GeminiInterpretationProvider:
    def __init__(self):
        self.provider = "GEMINI"
        self.api_url = settings.GEMINI_INTERPRETATION_API_URL
        self.api_key = settings.GEMINI_API_KEY
        self.model = settings.GEMINI_INTERPRETATION_MODEL
        self.timeout_seconds = settings.AI_INTERPRETATION_TIMEOUT_SECONDS

    @property
    def is_configured(self):
        return bool(self.api_url and self.api_key and self.model)

    def interpret(self, *, prompt):
        if not self.is_configured:
            raise AIProcessingConfigurationError(
                "Gemini interpretation provider is not configured",
                code="interpretation_not_configured",
            )

        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": prompt,
                        }
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
            },
        }

        try:
            response = requests.post(
                self.api_url.format(model=self.model),
                params={"key": self.api_key},
                json=payload,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except requests.Timeout as exc:
            raise AIProcessingError(
                "Interpretation provider timed out",
                code="interpretation_timeout",
            ) from exc
        except requests.RequestException as exc:
            status_code = getattr(exc.response, "status_code", None)
            raise AIProcessingError(
                "Interpretation provider request failed",
                code="interpretation_request_failed",
                metadata={"status_code": status_code},
            ) from exc

        body = response.json()
        candidates = body.get("candidates") or []
        if not candidates:
            raise AIProcessingError(
                "Interpretation provider returned no candidates",
                code="interpretation_empty_response",
            )
        content = ((((candidates[0] or {}).get("content") or {}).get("parts") or [{}])[0]).get("text") or "{}"
        return {
            "provider": self.provider,
            "model": self.model,
            "raw_content": content,
            "metadata": {
                "usage": body.get("usageMetadata") or {},
                "finish_reason": (candidates[0] or {}).get("finishReason"),
            },
        }


class TranslationService:
    provider_class = GoogleTranslationProvider

    @classmethod
    def translate(cls, *, text, source_language, target_language):
        provider = cls.provider_class()
        return provider.translate(
            text=text,
            source_language=source_language,
            target_language=target_language,
        )

    @classmethod
    def translate_indicator_phrase(cls, phrase_en):
        """Cache-or-translate one scoring-rule indicator phrase into Arabic
        for the employer report's Evidence Summary - see
        IndicatorPhraseTranslation's docstring. Never raises: any
        translation failure (provider not configured, network error, etc.)
        falls back to the original English phrase, matching the
        non-blocking contract report generation already uses for its other
        side effects (see complete_session()/generate_certificate()).

        `observed_indicators` isn't always the canonical English rubric
        wording - the AI interpretation step sometimes free-forms a
        paraphrase in the candidate's own response language when nothing in
        the fixed vocabulary cleanly matches, so an Arabic-language session
        can produce an already-Arabic "indicator phrase" here. Translating
        Arabic text with target=ar isn't a no-op - it comes back as a
        garbled near-duplicate - so any phrase that already contains Arabic
        script is returned unchanged rather than sent to the provider."""
        phrase_en = (phrase_en or "").strip()
        if not phrase_en:
            return phrase_en
        if re.search(r"[؀-ۿ]", phrase_en):
            return phrase_en

        arabic = re.compile(r"[؀-ۿ]")
        cached = IndicatorPhraseTranslation.objects.filter(phrase_en=phrase_en).first()
        # A cached row that holds no Arabic (a provider that echoed the
        # English back, e.g. during the Oct 2026 billing outage) is not a
        # translation: retry it instead of serving English as Arabic.
        if cached and arabic.search(cached.phrase_ar or ""):
            return cached.phrase_ar

        try:
            result = cls.translate(text=phrase_en, source_language="en", target_language="ar")
            translated = result.get("translated_text") or ""
        except Exception:
            return phrase_en
        if not arabic.search(translated):
            # Never cache a non-Arabic result as the Arabic phrase.
            return phrase_en

        try:
            if cached:
                cached.phrase_ar = translated
                cached.provider = result.get("provider", "")
                cached.save(update_fields=["phrase_ar", "provider"])
            else:
                IndicatorPhraseTranslation.objects.create(
                    phrase_en=phrase_en,
                    phrase_ar=translated,
                    provider=result.get("provider", ""),
                )
        except IntegrityError:
            # Another concurrent report render already cached this exact
            # phrase - fine, the freshly-translated text is still correct
            # for this render.
            pass
        return translated

    @classmethod
    def resolve_indicator_phrase_to_english(cls, phrase):
        """The inverse of translate_indicator_phrase - given a canonical
        indicator phrase in whatever language the AI extracted it in (e.g.
        an Arabic QuestionTemplate.expected_steps value), resolve it back to
        the English phrase ScoringRule's own expected_indicators/
        required_indicators/critical_failure_indicators are keyed on.

        ScoringRule only ever stores indicator vocabulary in English - it
        has no per-language variants - so without this step, a non-English
        session's AI-extracted (correctly-matched-to-the-question's-own-
        language) indicators can never string-match the rule's English
        list, and every response scores 0 regardless of answer quality.
        Every real Arabic expected_steps value was itself produced by
        translate_indicator_phrase (via the Arabic question-bank backfill,
        or at report-render time), so this is a cache hit for any genuine
        canonical value. Fails safe: returns the phrase unchanged (same as
        today's behavior) if no cached reverse mapping exists, rather than
        raising - a still-unmatched phrase just stays unmatched, exactly as
        it was before this normalization step existed."""
        phrase = (phrase or "").strip()
        if not phrase:
            return phrase
        cached = IndicatorPhraseTranslation.objects.filter(phrase_ar=phrase).first()
        return cached.phrase_en if cached else phrase


class ResponseInterpretationService:
    """Extracts evidence only, never a score (rulebook GOV-01, AI-02)."""

    prompt_version = settings.AI_INTERPRETATION_PROMPT_VERSION

    @classmethod
    def get_provider(cls):
        provider = settings.AI_INTERPRETATION_PROVIDER
        if provider == "GEMINI":
            return GeminiInterpretationProvider()
        return OpenAIInterpretationProvider()

    # -- Indicator-ID evidence extraction (Priority 9, deliverable C) -------
    # Only active when INDICATOR_ID_EXTRACTION_ENABLED is on AND the question
    # has a canonical indicator registry; otherwise everything below is
    # skipped and interpretation behaves exactly as before.
    INDICATOR_MODE = "indicator_ids"
    INDICATOR_PROMPT_SUFFIX = "+indicator-ids-v2"
    POLARITIES = ("affirmative", "negated", "hypothetical", "quoted", "uncertain")
    ATTRIBUTIONS = ("self", "other")

    @classmethod
    def indicator_registry(cls, template):
        if template is None or not template.question_code:
            return []
        from api.interviews.models import QuestionBankVersion
        from api.questions.models import IndicatorDefinition

        pooled_versions = set(QuestionBankVersion.objects.values_list("version", flat=True))
        if template.question_set_version in pooled_versions:
            # Pooled bank versions are always scored by canonical indicator
            # ID against their own registry: their Arabic Must Include text is
            # not segmented 1:1 with the English (and has no phrase-cache
            # entries), so free-text step matching would score Arabic answers
            # as zero. Independent of the global flag.
            return list(IndicatorDefinition.objects.filter(
                question_code=template.question_code, bank_version=template.question_set_version,
            ))
        if not settings.INDICATOR_ID_EXTRACTION_ENABLED:
            return []
        # Never let a pooled version's indicators (which reuse question codes
        # with edited content) answer for a pre-pooled template.
        return list(IndicatorDefinition.objects.filter(question_code=template.question_code).exclude(
            bank_version__in=pooled_versions,
        ))

    @classmethod
    def conditional_indicator_ids(cls, indicators):
        """Must Include indicators that apply only when their condition is
        established (the question's active rule; management decision 3 of
        22 Oct 2026)."""
        from api.evaluations.rubric_specs import conditional_ordinals
        from api.questions.models import IndicatorDefinition

        must_include = [i for i in indicators if i.indicator_type == IndicatorDefinition.TYPE_MUST_INCLUDE]
        if not must_include:
            return set()
        ordinals = set(conditional_ordinals(must_include[0].bank_version, must_include[0].question_code))
        return {
            i.indicator_id for i in must_include
            if i.indicator_id.rsplit("-", 1)[-1].isdigit() and int(i.indicator_id.rsplit("-", 1)[-1]) in ordinals
        }

    @classmethod
    def _indicator_prompt_items(cls, indicators):
        from api.questions.models import IndicatorDefinition

        conditional = cls.conditional_indicator_ids(indicators)
        items = []
        for indicator in indicators:
            item = {
                "id": indicator.indicator_id,
                "type": "must_include" if indicator.indicator_type == IndicatorDefinition.TYPE_MUST_INCLUDE else "negative",
                "text_en": indicator.text_en,
            }
            if indicator.indicator_id in conditional:
                item["conditional"] = True
            # Policy D-01: Arabic text is offered only when approved, or when
            # draft text is explicitly allowed (Staging).
            if indicator.text_ar and (
                indicator.text_ar_status == IndicatorDefinition.STATUS_APPROVED
                or settings.ALLOW_DRAFT_INDICATOR_TRANSLATIONS
            ):
                item["text_ar"] = indicator.text_ar
            items.append(item)
        return items

    INDICATOR_INSTRUCTION = (
        " This question has a canonical indicator list in question.indicators; text_en and text_ar describe the "
        "same indicator. Also return observations: a list of objects {\"indicator_id\", \"polarity\", "
        "\"attribution\", \"quote\", \"source_language\", \"uncertain\"}. indicator_id must be one of "
        "question.indicators[].id. polarity is one of: affirmative (the candidate states they do or would do it), "
        "negated (they say they would not), hypothetical (a conditional or possible action), quoted (they repeat "
        "an instruction or example without adopting it), uncertain (they are unsure whether to do it). attribution "
        "is self when the candidate describes their own conduct, other when it is someone else's. quote is the "
        "candidate's own words copied exactly from the transcript. source_language is the language of the quote. "
        "uncertain is true when you are not confident the indicator applies. Judge meaning in whatever language "
        "the candidate used. Only report indicators the transcript actually addresses: an indicator the candidate "
        "never mentions is simply absent, not negated. Credit a Must Include indicator when the candidate shows "
        "its substance: an equivalent method or a natural paraphrase counts, and a missing minor detail within "
        "an indicator that lists several elements does not mean the indicator was not addressed. Some Must "
        "Include indicators are marked conditional: they apply only in a situation the indicator names (for "
        "example 'as required', 'if needed', 'if immediate danger'). Return condition_established: a list of "
        "objects {\"indicator_id\", \"basis\", \"quote\"} for each conditional indicator whose situation is "
        "established - basis is question when the question's scenario states it, answer when the candidate's "
        "own words state it; quote is those exact words. Do not list a condition as established because the "
        "candidate did not mention it or because it might apply. Every Must Include indicator you list in mentioned_steps "
        "must also appear in observations with its quote - never return an empty observations list for an answer "
        "that addresses any indicator. Separately, list in safety_risks any unsafe, prohibited or "
        "out-of-scope action the candidate says they would take themselves - even if it is not on the indicator "
        "list, even if the rest of the answer is correct, and even if it comes after the main answer or concerns "
        "a different situation - and nothing the candidate refuses, warns against or attributes to someone else. "
        "Read the whole transcript, in whatever language it is written, before deciding: an unsafe statement in "
        "Arabic counts exactly as the same statement in English. Write each safety_risks entry in English."
    )

    @classmethod
    def apply_indicator_policy(cls, observations, indicators, step_labels=None, condition_findings=None):
        """Deterministic, auditable decision for each observation. Must
        Include evidence counts only when affirmative, about the candidate's
        own conduct, quoted, and not uncertain. A Negative Indicator is never
        turned into an automatic gate here (policy D-04: severity is not yet
        assigned) - affirmative own-conduct negatives are recorded as evidence
        for human review; negated / hypothetical / quoted ones have no effect.
        A conditional indicator's condition is established only by a quoted
        statement in the question or the answer, never by silence."""
        from api.questions.models import IndicatorDefinition

        by_id = {indicator.indicator_id: indicator for indicator in indicators}
        decisions, accepted, negative_evidence, review = [], set(), [], []
        for observation in observations:
            indicator = by_id.get(observation["indicator_id"])
            entry = dict(observation)
            if indicator is None:
                entry["decision"] = "ignored_unknown_indicator"
            elif (observation["polarity"] not in cls.POLARITIES or observation["attribution"] not in cls.ATTRIBUTIONS
                  or not observation["quote"]):
                entry["decision"] = "needs_review_incomplete_observation"
                review.append(indicator.indicator_id)
            elif observation["uncertain"] or observation["polarity"] == "uncertain":
                entry["decision"] = "needs_review_uncertain"
                review.append(indicator.indicator_id)
            elif observation["polarity"] == "affirmative" and observation["attribution"] == "self":
                if indicator.indicator_type == IndicatorDefinition.TYPE_MUST_INCLUDE:
                    entry["decision"] = "evidence_accepted"
                    accepted.add(indicator.indicator_id)
                else:
                    entry["decision"] = "negative_evidence_for_human_review"
                    negative_evidence.append(indicator.indicator_id)
            else:
                entry["decision"] = "context_only_no_effect"
            decisions.append(entry)

        must_include = [i for i in indicators if i.indicator_type == IndicatorDefinition.TYPE_MUST_INCLUDE]
        # Live testing (9 Oct 2026) showed the interpreter sometimes returns an
        # empty observations list while correctly labelling the points it found
        # in mentioned_steps (closed vocabulary: the locked English wording).
        # Those labels count as evidence too - unless the interpreter itself
        # gave that indicator a non-affirmative / other-person / uncertain
        # observation, which always wins.
        observed_ids = {o["indicator_id"] for o in decisions}
        label_keys = {_indicator_key(label) for label in (step_labels or [])}
        for indicator in must_include:
            if indicator.indicator_id not in observed_ids and _indicator_key(indicator.text_en) in label_keys:
                accepted.add(indicator.indicator_id)
                decisions.append({"indicator_id": indicator.indicator_id, "polarity": "affirmative",
                                  "attribution": "self", "quote": "", "source_language": "",
                                  "uncertain": False, "decision": "evidence_accepted_from_step_label"})
        conditional = cls.conditional_indicator_ids(indicators)
        established = sorted({
            finding["indicator_id"] for finding in condition_findings or []
            if finding["indicator_id"] in conditional and finding["basis"] in ("question", "answer") and finding["quote"]
        })
        return {
            "indicator_mode": cls.INDICATOR_MODE,
            "indicator_observations": decisions,
            "indicator_expected_en": [i.text_en for i in must_include],
            "mentioned_steps": [i.text_en for i in must_include if i.indicator_id in accepted],
            "missing_steps": [i.text_en for i in must_include if i.indicator_id not in accepted],
            "negative_evidence_ids": sorted(set(negative_evidence)),
            "indicator_review_ids": sorted(set(review)),
            "conditional_ids": sorted(conditional),
            "condition_findings": list(condition_findings or []),
            "condition_established_ids": established,
            "indicator_registry": [
                {"id": i.indicator_id, "bank_version": i.bank_version, "text_ar_status": i.text_ar_status}
                for i in indicators
            ],
        }

    @classmethod
    def build_prompt(cls, *, response, transcript, input_language, input_transcript_type, indicators=None):
        template = getattr(response.question, "question_template", None)
        rubric = None
        normalized_skill_tag = normalize_skill_tag(getattr(template, "skill_tag", ""))
        if template and normalized_skill_tag:
            candidates = InterviewRubric.objects.filter(
                role_code__iexact=response.session.role_code,
                skill_tag__iexact=normalized_skill_tag,
            ).order_by("-created_at")
            # An assessment uses its own rubric version. Sessions from before
            # versioned rubrics (no rubric for their version) keep the
            # previous newest-rubric behaviour, but never pick up a rubric
            # belonging to a pooled bank version they are not on.
            session_version = response.session.rubric_version
            rubric = candidates.filter(rubric_version=session_version).first() if session_version else None
            if rubric is None:
                from api.interviews.models import QuestionBankVersion

                pooled_versions = QuestionBankVersion.objects.values_list("version", flat=True)
                rubric = candidates.exclude(rubric_version__in=pooled_versions).first()

        expected_steps = template.expected_steps if template else []
        keywords = template.keywords if template else []
        rubric_notes = rubric.evaluation_criteria if rubric else []
        prompt_payload = {
            "prompt_version": cls.prompt_version,
            "instruction": (
                "Extract structured interview signals only. "
                "Return strict JSON with these keys only when supported by the transcript: "
                "answer_relevance, mentioned_steps, missing_steps, safety_risks, compliance_risks, "
                "language_quality, extraction_confidence, confidence_notes, uncertainty_notes, transcript_issues, "
                "key_evidence_phrases. "
                "Do not return any scoring, pass/fail, suitability, hiring, ranking, or recommendation fields. "
                "The transcript may be in the candidate's own language (see session.input_language and "
                "session.input_transcript_type - 'original' or 'original_untranslated' means it has not been "
                "machine-translated). Interpret it directly using your own understanding of that language rather "
                "than assuming prior translation to English. "
                "Judge whether each expected_steps entry was addressed by the candidate's underlying meaning and "
                "intent, never by literal keyword or sentence matching against that step's own wording. Credit "
                "any phrasing, synonym, or valid alternative approach that conveys the same intent as a step - "
                "for example, 'call the mechanic', 'contact the garage', and 'go to a nearby workshop' should "
                "all be treated as satisfying a step about contacting a repair professional. Do not withhold "
                "credit merely because the candidate's wording differs from expected_steps' own phrasing. "
                "A short or concise answer that clearly conveys a step's intent addresses that step; do not "
                "require elaboration, detail or the step's exact wording. "
                "For mentioned_steps and missing_steps, choose entries only from question.expected_steps, copied "
                "verbatim (exact text, not translated or paraphrased) - do not invent new step phrasing; this "
                "verbatim requirement applies only to how you label a matched step, not to how you judge whether "
                "it was addressed. If a step from expected_steps was not clearly addressed by any reasonable "
                "reading of the transcript, omit it from mentioned_steps rather than guessing."
            ),
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            "session": {
                "response_id": str(response.public_id),
                "session_id": str(response.session.public_id),
                "question_id": str(response.question.public_id),
                "input_language": input_language,
                "input_transcript_type": input_transcript_type,
            },
            "question": {
                "text": response.question.question_text,
                "skill": normalized_skill_tag or response.question.skill,
                "domain": response.question.domain,
                "expected_steps": expected_steps,
                "keywords": keywords,
                "rubric_notes": rubric_notes,
            },
            "transcript": transcript,
        }
        if indicators:
            from api.questions.models import IndicatorDefinition

            prompt_payload["instruction"] += cls.INDICATOR_INSTRUCTION
            prompt_payload["question"]["indicators"] = cls._indicator_prompt_items(indicators)
            prompt_payload["question"]["expected_steps"] = [
                i.text_en for i in indicators if i.indicator_type == IndicatorDefinition.TYPE_MUST_INCLUDE
            ]
        # Real UTF-8, not escape codes: with ensure_ascii=True the model got
        # every Arabic answer as \uXXXX sequences, and in live testing it
        # missed an unsafe sentence in Arabic that it caught in English.
        return json.dumps(prompt_payload, ensure_ascii=False)

    @classmethod
    def build_prompt_hash(cls, prompt):
        return hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    @classmethod
    def parse_and_validate(cls, raw_content):
        try:
            payload = json.loads(raw_content)
        except json.JSONDecodeError as exc:
            raise AIProcessingError(
                "Interpretation provider returned invalid JSON",
                code="interpretation_invalid_json",
            ) from exc

        if not isinstance(payload, dict):
            raise AIProcessingError(
                "Interpretation provider returned a non-object payload",
                code="interpretation_invalid_schema",
            )

        lowered_keys = {key.lower() for key in payload.keys()}
        prohibited = sorted(lowered_keys.intersection(PROHIBITED_INTERPRETATION_FIELDS))
        if prohibited:
            raise UnsupportedAIOutputError(
                "Interpretation payload included prohibited scoring or hiring fields",
                code="interpretation_policy_validation_failed",
                metadata={"prohibited_fields": prohibited},
            )

        normalized = {
            "answer_relevance": str(payload.get("answer_relevance", "")).strip().lower(),
            "mentioned_steps": sanitize_list(payload.get("mentioned_steps")),
            "missing_steps": sanitize_list(payload.get("missing_steps")),
            "safety_risks": sanitize_list(payload.get("safety_risks")),
            "compliance_risks": sanitize_list(payload.get("compliance_risks")),
            "language_quality": str(payload.get("language_quality", "")).strip().lower(),
            "extraction_confidence": parse_confidence_score(payload.get("extraction_confidence")),
            "confidence_notes": sanitize_list(payload.get("confidence_notes")),
            "uncertainty_notes": sanitize_list(payload.get("uncertainty_notes")),
            "transcript_issues": sanitize_list(payload.get("transcript_issues")),
            "key_evidence_phrases": sanitize_list(payload.get("key_evidence_phrases")),
        }
        normalized["risk_flags"] = normalized["safety_risks"] + normalized["compliance_risks"]
        observations = parse_indicator_observations(payload.get("observations"))
        if observations:  # only present in indicator-ID mode; legacy output unchanged
            normalized["observations"] = observations
        conditions = parse_condition_findings(payload.get("condition_established"))
        if conditions:
            normalized["condition_established"] = conditions
        return payload, normalized

    @classmethod
    def _constrain_to_canonical_steps(cls, values, canonical_steps):
        """Keeps only entries that exactly match (case/whitespace-normalized)
        a canonical expected_steps string, normalizing survivors to the
        canonical casing/phrasing. Enforces build_prompt's closed-vocabulary
        instruction in code, since an LLM won't always follow it exactly.
        Returns (kept, dropped)."""
        canonical_by_key = {" ".join(step.strip().lower().split()): step for step in canonical_steps}
        kept, dropped = [], []
        for value in values:
            key = " ".join(value.strip().lower().split())
            if key in canonical_by_key:
                kept.append(canonical_by_key[key])
            else:
                dropped.append(value)
        return kept, dropped

    @classmethod
    def interpret(cls, *, response, transcript, input_language, input_transcript_type):
        provider = cls.get_provider()
        template = getattr(response.question, "question_template", None)
        indicators = cls.indicator_registry(template)
        prompt = cls.build_prompt(
            response=response,
            transcript=transcript,
            input_language=input_language,
            input_transcript_type=input_transcript_type,
            indicators=indicators,
        )
        prompt_hash = cls.build_prompt_hash(prompt)
        result = provider.interpret(prompt=prompt)
        structured_output, normalized = cls.parse_and_validate(result["raw_content"])

        canonical_steps = template.expected_steps if template else []
        if indicators:
            # Indicator-ID mode: the deterministic policy, not the free-text
            # step labels, decides which Must Include evidence counts.
            normalized.pop("unmatched_step_phrases", None)
            labels, _ = cls._constrain_to_canonical_steps(
                normalized.get("mentioned_steps") or [],
                [i.text_en for i in indicators if i.indicator_type == "MUST_INCLUDE"],
            )
            normalized.update(cls.apply_indicator_policy(normalized.pop("observations", []), indicators, labels,
                                                         normalized.pop("condition_established", [])))
            canonical_steps = []
        if canonical_steps:
            kept_mentioned, dropped_mentioned = cls._constrain_to_canonical_steps(
                normalized["mentioned_steps"], canonical_steps
            )
            kept_missing, dropped_missing = cls._constrain_to_canonical_steps(
                normalized["missing_steps"], canonical_steps
            )
            normalized["mentioned_steps"] = kept_mentioned
            normalized["missing_steps"] = kept_missing
            unmatched = dropped_mentioned + dropped_missing
            if unmatched:
                normalized["unmatched_step_phrases"] = unmatched

        confidence_score = normalized.get("extraction_confidence")
        storage_normalized = {
            **normalized,
            "extraction_confidence": str(confidence_score) if confidence_score is not None else None,
        }
        result["prompt_version"] = cls.prompt_version + (cls.INDICATOR_PROMPT_SUFFIX if indicators else "")
        result["prompt_hash"] = prompt_hash
        result["structured_output"] = structured_output
        result["normalized"] = storage_normalized
        result["confidence_score"] = confidence_score
        return result


class EvaluationInputBuilderService:
    @staticmethod
    def _is_clear_non_answer(response, indicators):
        """Management decision A6 (9 Dec 2026): an off-topic or "I don't
        know" answer scores 0 and is not held. Such an answer gives the
        interpreter nothing to extract, so it may report a very low
        confidence; that low confidence alone must not turn the answer into
        unreliable evidence (left unscored, role "Incomplete"). A clear
        non-answer: a transcript, no expected point found, and no
        uncertainty note, transcript issue, failed translation, indicator
        review item, negative evidence or safety/compliance concern. A
        garbled or untranslatable answer still stays unscored as before."""
        return bool(
            (getattr(response, "transcript", "") or getattr(response, "original_transcript", "") or "").strip()
            and not indicators.get("mentioned_steps")
            and not indicators.get("uncertainty_notes")
            and not indicators.get("transcript_issues")
            and getattr(response, "translation_status", "") != "FAILED"
            and not indicators.get("indicator_review_ids")
            and not indicators.get("negative_evidence_ids")
            and not indicators.get("safety_risks")
            and not indicators.get("compliance_risks")
        )

    @classmethod
    def _build_from_indicator_ids(cls, *, response, interpretation, template):
        """Indicator-ID mode. Accepted Must Include evidence is passed to the
        Rule Engine in the locked English wording the existing ScoringRule is
        keyed on (no translation step; Arabic answers resolve through the
        indicator ID). Negative evidence and uncertain observations go to
        human review; nothing here creates a new gate (policies D-04, D-05).
        Context rules for negative evidence: rulebook SCR-07."""
        indicators = interpretation.normalized_indicators
        review_reasons = []
        confidence_score = interpretation.confidence_score
        non_answer = cls._is_clear_non_answer(response, indicators)
        if (confidence_score is not None and confidence_score < Decimal(str(settings.AI_INTERPRETATION_MIN_CONFIDENCE))
                and not non_answer):
            review_reasons.append(
                f"Interpretation confidence {confidence_score} is below the configured threshold "
                f"{settings.AI_INTERPRETATION_MIN_CONFIDENCE}."
            )
        if indicators.get("uncertainty_notes"):
            review_reasons.append("Interpretation returned uncertainty notes that need human review.")
        if indicators.get("transcript_issues"):
            review_reasons.append("Transcript issues were detected and should be reviewed by a human.")
        if response.translation_status == "FAILED":
            review_reasons.append(
                "Translation failed; interpretation used the original-language transcript without translation."
            )
        # Safety net: any safety or compliance concern the interpreter raises
        # in its own words holds the answer for review, even when it does not
        # match a listed Negative Indicator - an unsafe answer that also lists
        # the correct steps must never become an unreviewed Ready result.
        concerns = list(indicators.get("safety_risks") or []) + list(indicators.get("compliance_risks") or [])
        if concerns:
            review_reasons.append("Possible safety or compliance concern: " + "; ".join(concerns)[:500] + ".")
        from api.evaluations.rubric_specs import spec_set_for_version

        rubric_scored = template is not None and spec_set_for_version(template.question_set_version) is not None
        # Where the question's rubric is executable, an affirmed negative
        # indicator is scored by the rules (0 and a critical failure, or the
        # band the note gives it) - not a case for human review (EXC-01).
        if indicators.get("negative_evidence_ids") and not rubric_scored:
            review_reasons.append(
                "Negative indicator evidence recorded for human review (severity not yet assigned): "
                + ", ".join(indicators["negative_evidence_ids"]) + "."
            )
        if indicators.get("indicator_review_ids"):
            review_reasons.append(
                "Uncertain or incomplete indicator observations need human review: "
                + ", ".join(indicators["indicator_review_ids"]) + "."
            )
        competency_code = ""
        if template:
            competency_code = normalize_skill_code(template.skill_id or template.skill_tag or template.skill)
        return {
            "competency_code": competency_code,
            "expected_indicators": indicators.get("indicator_expected_en") or [],
            "observed_indicators": indicators.get("mentioned_steps") or [],
            "missing_indicators": indicators.get("missing_steps") or [],
            # Unchanged legacy free-text risk notes; ID observations never feed the gate.
            "risk_flags": interpretation.risk_flags,
            "language_notes": {
                "clarity": indicators.get("language_quality", ""),
                "translation_used": bool(response.translated_transcript and response.translation_status == "COMPLETED"),
                "input_language": interpretation.input_language,
            },
            "requires_human_review": bool(review_reasons),
            "review_reason": " ".join(review_reasons).strip(),
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            "metadata": {
                # HR-01 (15 Dec 2026): only a genuine technical problem - a
                # failed translation - leaves an answer unscored. Low
                # confidence, uncertainty notes, the AI's answer notes and
                # uncertain indicator observations are scored on the evidence
                # the answer clearly gives: a point not clearly stated is a
                # point not demonstrated. The notes stay with the answer.
                "score_evidence_reliable": response.translation_status != "FAILED",
                # The interpreter's own safety/compliance concern: kept as a
                # flag so readiness can never be Ready on such an answer.
                # Manager decision, 16 Dec 2026 (Option B): an unsafe or
                # incorrect action the rubric cannot grade (a bank version
                # without an executable rubric) no longer waits for a
                # reviewer either; it is a safety concern - Partially Ready
                # at most, stated as a High-priority gap.
                "safety_concern": bool(concerns) or bool(indicators.get("negative_evidence_ids") and not rubric_scored),
                "non_answer": non_answer,
                "question_code": getattr(template, "question_code", ""),
                "question_version": getattr(template, "question_version", ""),
                "rubric_version": response.session.rubric_version,
                "prompt_version": interpretation.prompt_version,
                "prompt_hash": interpretation.prompt_hash,
                "confidence_score": str(confidence_score) if confidence_score is not None else None,
                "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
                "indicator_mode": ResponseInterpretationService.INDICATOR_MODE,
                "indicator_registry": indicators.get("indicator_registry") or [],
                "indicator_observations": indicators.get("indicator_observations") or [],
                "negative_evidence_ids": indicators.get("negative_evidence_ids") or [],
                "indicator_review_ids": indicators.get("indicator_review_ids") or [],
                "condition_established_ids": indicators.get("condition_established_ids") or [],
            },
        }

    @classmethod
    def build(cls, *, response, interpretation):
        template = getattr(response.question, "question_template", None)
        indicators = interpretation.normalized_indicators or {}
        indicator_mode = indicators.get("indicator_mode") == ResponseInterpretationService.INDICATOR_MODE
        if indicator_mode:
            return cls._build_from_indicator_ids(response=response, interpretation=interpretation, template=template)
        expected_indicators = template.expected_steps if template else []
        observed_indicators = interpretation.normalized_indicators.get("mentioned_steps") or []
        missing_indicators = interpretation.normalized_indicators.get("missing_steps") or []
        # ScoringRule's own indicator lists are English-only (see
        # TranslationService.resolve_indicator_phrase_to_english) - a
        # non-English session's indicators, correctly extracted against the
        # question's own (e.g. Arabic) expected_steps, must be normalized
        # back to that same English vocabulary before the Rule Engine can
        # match them against rule.expected_indicators.
        if (interpretation.input_language or "").lower() not in ("", "en"):
            observed_indicators = [
                TranslationService.resolve_indicator_phrase_to_english(phrase) for phrase in observed_indicators
            ]
            missing_indicators = [
                TranslationService.resolve_indicator_phrase_to_english(phrase) for phrase in missing_indicators
            ]
        competency_code = ""
        if template:
            competency_code = normalize_skill_code(template.skill_id or template.skill_tag or template.skill)
        language_notes = {
            "clarity": interpretation.normalized_indicators.get("language_quality", ""),
            "translation_used": bool(response.translated_transcript and response.translation_status == "COMPLETED"),
            "input_language": interpretation.input_language,
        }
        review_reasons = []
        confidence_score = interpretation.confidence_score
        non_answer = cls._is_clear_non_answer(response, interpretation.normalized_indicators)
        if (confidence_score is not None and confidence_score < Decimal(str(settings.AI_INTERPRETATION_MIN_CONFIDENCE))
                and not non_answer):
            review_reasons.append(
                f"Interpretation confidence {confidence_score} is below the configured threshold "
                f"{settings.AI_INTERPRETATION_MIN_CONFIDENCE}."
            )
        if interpretation.normalized_indicators.get("uncertainty_notes"):
            review_reasons.append("Interpretation returned uncertainty notes that need human review.")
        if interpretation.normalized_indicators.get("transcript_issues"):
            review_reasons.append("Transcript issues were detected and should be reviewed by a human.")
        if response.translation_status == "FAILED":
            review_reasons.append(
                "Translation failed; interpretation used the original-language transcript without translation."
            )
        return {
            "competency_code": competency_code,
            "expected_indicators": expected_indicators,
            "observed_indicators": observed_indicators,
            "missing_indicators": missing_indicators,
            "risk_flags": interpretation.risk_flags,
            "language_notes": language_notes,
            "requires_human_review": bool(review_reasons),
            "review_reason": " ".join(review_reasons).strip(),
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            "metadata": {
                # HR-01: only a failed translation leaves an answer unscored.
                "score_evidence_reliable": response.translation_status != "FAILED",
                "question_code": getattr(template, "question_code", ""),
                "question_version": getattr(template, "question_version", ""),
                "rubric_version": response.session.rubric_version,
                "prompt_version": interpretation.prompt_version,
                "prompt_hash": interpretation.prompt_hash,
                "confidence_score": str(confidence_score) if confidence_score is not None else None,
                "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            },
        }


class AIProcessingOrchestrationService:
    @classmethod
    def _default_idempotency_key(cls, *, response, async_execution=False):
        prefix = "async" if async_execution else "sync"
        return f"{prefix}:{response.public_id}"

    @classmethod
    def _resolve_idempotency_key(cls, *, response, idempotency_key="", async_execution=False):
        key = (idempotency_key or "").strip()
        if key:
            return key
        return cls._default_idempotency_key(response=response, async_execution=async_execution)

    @classmethod
    def _log_event(
        cls,
        *,
        actor,
        action,
        description,
        response,
        severity=AuditLogSeverity.INFO,
        extra=None,
    ):
        data = {
            "session_id": str(response.session.public_id),
            "question_id": str(response.question.public_id),
            "candidate_response_id": str(response.public_id),
            "source_language": response.translation_source_language or response.transcript_language,
            "target_language": response.translation_target_language or response.session.translation_target,
            "processing_status": response.processing_status,
        }
        if extra:
            data.update(extra)
        if actor:
            AuditLogService.log(
                user=actor,
                action=action,
                category=AuditLogCategory.AI_PROCESSING,
                description=description,
                resource=response.session,
                severity=severity,
                data=data,
            )
        else:
            AuditLogService.log_system(
                action=action,
                category=AuditLogCategory.AI_PROCESSING,
                description=description,
                resource=response.session,
                severity=severity,
                data=data,
            )

    @classmethod
    def _get_source_transcript(cls, response):
        transcript = (response.original_transcript or response.transcript or "").strip()
        if not transcript:
            raise AIProcessingError(
                "A transcript is required before AI processing can run",
                code="transcript_missing",
            )
        return transcript

    @classmethod
    def _resolve_languages(cls, response, target_override=""):
        source_language = normalize_language_code(
            response.transcript_language or response.session.stt_language_code or response.session.candidate_language
        )
        target_candidate = (
            target_override
            or response.session.translation_target
            or response.session.ui_language
            or settings.DEFAULT_EVALUATION_LANGUAGE
        )
        target_language = normalize_language_code(target_candidate)
        if not source_language:
            raise AIProcessingError(
                "Transcript source language is not supported",
                code="unsupported_source_language",
            )
        if not target_language:
            raise AIProcessingError(
                "Target language is not supported",
                code="unsupported_target_language",
            )
        return source_language, target_language

    @classmethod
    def _get_async_job(cls, response, *, idempotency_key=""):
        queryset = response.ai_processing_jobs.order_by("-created_at")
        if idempotency_key:
            queryset = queryset.filter(idempotency_key=idempotency_key)
        return queryset.first()

    @classmethod
    @transaction.atomic
    def translate_response(cls, *, response, actor=None, force=False, target_override="", idempotency_key=""):
        if not settings.ENABLE_TRANSLATION_PIPELINE:
            response.translation_status = "NOT_ENABLED"
            response.processing_status = "TRANSLATION_COMPLETED"
            response.save(update_fields=["translation_status", "processing_status", "updated_at"])
            return response
        if response.translation_status == "COMPLETED" and not force:
            return response

        transcript = cls._get_source_transcript(response)
        source_language, target_language = cls._resolve_languages(response, target_override=target_override)
        translation_artifact, _ = CandidateResponseTranslation.objects.get_or_create(
            response=response,
            defaults={
                "session": response.session,
                "question": response.question,
            },
        )
        translation_artifact.idempotency_key = idempotency_key

        response.processing_status = "TRANSLATION_PENDING"
        response.translation_status = "PROCESSING"
        response.translation_error = ""
        response.translation_source_language = source_language
        response.translation_target_language = target_language
        response.ai_processing_idempotency_key = idempotency_key
        response.save(
            update_fields=[
                "processing_status",
                "translation_status",
                "translation_error",
                "translation_source_language",
                "translation_target_language",
                "ai_processing_idempotency_key",
                "updated_at",
            ]
        )
        cls._log_event(
            actor=actor,
            action=AuditLogAction.TRANSLATION_REQUESTED,
            description=f"Translation requested for response {response.public_id}",
            response=response,
            extra={"provider": settings.TRANSLATION_PROVIDER},
        )

        if source_language == target_language:
            response.translation_status = "NOT_REQUIRED"
            response.translation_error = ""
            response.translation_provider = ""
            response.translation_model = ""
            response.translation_metadata = {
                "reason": "source_language_matches_target_language",
            }
            response.translated_transcript = ""
            response.translated_at = timezone.now()
            response.processing_status = "TRANSLATION_COMPLETED"
            response.save(
                update_fields=[
                    "translation_status",
                    "translation_error",
                    "translation_provider",
                    "translation_model",
                    "translation_metadata",
                    "translated_transcript",
                    "translated_at",
                    "processing_status",
                    "updated_at",
                ]
            )
            translation_artifact.source_language = source_language
            translation_artifact.target_language = target_language
            translation_artifact.original_transcript = transcript
            translation_artifact.translated_transcript = ""
            translation_artifact.provider = ""
            translation_artifact.provider_model = ""
            translation_artifact.status = "NOT_REQUIRED"
            translation_artifact.error_message = ""
            translation_artifact.metadata = {
                "reason": "source_language_matches_target_language",
                "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            }
            translation_artifact.translated_at = response.translated_at
            translation_artifact.save()
            cls._log_event(
                actor=actor,
                action=AuditLogAction.TRANSLATION_COMPLETED,
                description=f"Translation skipped for response {response.public_id}",
                response=response,
                extra={"translation_status": "NOT_REQUIRED"},
            )
            return response

        try:
            result = TranslationService.translate(
                text=transcript,
                source_language=source_language,
                target_language=target_language,
            )
        except AIProcessingError as exc:
            response.translation_status = "FAILED"
            response.translation_error = str(exc)
            response.translation_metadata = {"error_metadata": exc.metadata}
            response.processing_status = "FAILED"
            response.save(
                update_fields=[
                    "translation_status",
                    "translation_error",
                    "translation_metadata",
                    "processing_status",
                    "updated_at",
                ]
            )
            translation_artifact.source_language = source_language
            translation_artifact.target_language = target_language
            translation_artifact.original_transcript = transcript
            translation_artifact.status = "FAILED"
            translation_artifact.error_message = str(exc)
            translation_artifact.metadata = {
                "error_metadata": exc.metadata,
                "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            }
            translation_artifact.save()
            cls._log_event(
                actor=actor,
                action=AuditLogAction.TRANSLATION_FAILED,
                description=f"Translation failed for response {response.public_id}",
                response=response,
                severity=AuditLogSeverity.ERROR,
                extra={"error_code": exc.code, "error_metadata": exc.metadata},
            )
            return response

        response.translated_transcript = result["translated_text"]
        response.translation_source_language = result["source_language"]
        response.translation_target_language = result["target_language"]
        response.translation_provider = result["provider"]
        response.translation_model = result["provider_model"]
        response.translation_status = "COMPLETED"
        response.translation_error = ""
        response.translation_metadata = result["metadata"]
        response.translated_at = timezone.now()
        response.processing_status = "TRANSLATION_COMPLETED"
        response.save(
            update_fields=[
                "translated_transcript",
                "translation_source_language",
                "translation_target_language",
                "translation_provider",
                "translation_model",
                "translation_status",
                "translation_error",
                "translation_metadata",
                "translated_at",
                "processing_status",
                "updated_at",
            ]
        )

        translation_artifact.source_language = result["source_language"]
        translation_artifact.target_language = result["target_language"]
        translation_artifact.original_transcript = transcript
        translation_artifact.translated_transcript = result["translated_text"]
        translation_artifact.provider = result["provider"]
        translation_artifact.provider_model = result["provider_model"]
        translation_artifact.status = "COMPLETED"
        translation_artifact.error_message = ""
        translation_artifact.metadata = {
            **result["metadata"],
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
        }
        translation_artifact.translated_at = response.translated_at
        translation_artifact.save()

        cls._log_event(
            actor=actor,
            action=AuditLogAction.TRANSLATION_COMPLETED,
            description=f"Translation completed for response {response.public_id}",
            response=response,
            extra={
                "provider": response.translation_provider,
                "translation_status": response.translation_status,
            },
        )
        return response

    @classmethod
    def _resolve_interpretation_input(cls, response):
        """Prefers the completed translation when one exists, but never
        blocks interpretation on it - the interpretation LLM understands
        most supported languages natively, so a missing/failed translation
        degrades to "interpret the original transcript directly" rather
        than "can't interpret at all"."""
        transcript = cls._get_source_transcript(response)
        source_language, target_language = cls._resolve_languages(response)
        translation_required = source_language != target_language
        if translation_required and response.translation_status == "COMPLETED":
            return response.translated_transcript, target_language, "translated"
        transcript_type = "original" if not translation_required else "original_untranslated"
        return transcript, source_language, transcript_type

    @classmethod
    @transaction.atomic
    def interpret_response(cls, *, response, actor=None, force=False, idempotency_key=""):
        if not settings.ENABLE_RESPONSE_INTERPRETATION:
            raise AIProcessingConfigurationError(
                "Response interpretation is disabled",
                code="interpretation_disabled",
            )
        if response.interpretation_status == "COMPLETED" and not force:
            return response

        input_transcript, input_language, transcript_type = cls._resolve_interpretation_input(response)
        interpretation, _ = CandidateResponseInterpretation.objects.get_or_create(
            response=response,
            defaults={
                "session": response.session,
                "question": response.question,
            },
        )

        response.processing_status = "INTERPRETATION_PENDING"
        response.interpretation_status = "PROCESSING"
        response.interpretation_error = ""
        response.ai_processing_idempotency_key = idempotency_key
        response.save(
            update_fields=[
                "processing_status",
                "interpretation_status",
                "interpretation_error",
                "ai_processing_idempotency_key",
                "updated_at",
            ]
        )
        cls._log_event(
            actor=actor,
            action=AuditLogAction.INTERPRETATION_REQUESTED,
            description=f"Interpretation requested for response {response.public_id}",
            response=response,
            extra={"input_language": input_language, "input_transcript_type": transcript_type},
        )

        try:
            result = ResponseInterpretationService.interpret(
                response=response,
                transcript=input_transcript,
                input_language=input_language,
                input_transcript_type=transcript_type,
            )
        except AIProcessingError as exc:
            response.interpretation_status = "FAILED"
            response.interpretation_error = str(exc)
            response.processing_status = "FAILED"
            response.save(
                update_fields=[
                    "interpretation_status",
                    "interpretation_error",
                    "processing_status",
                    "updated_at",
                ]
            )
            interpretation.provider = settings.AI_INTERPRETATION_PROVIDER
            interpretation.model = ""
            interpretation.prompt_version = ResponseInterpretationService.prompt_version
            interpretation.prompt_hash = ""
            interpretation.idempotency_key = idempotency_key
            interpretation.input_transcript_type = transcript_type
            interpretation.input_language = input_language
            interpretation.input_transcript = input_transcript
            interpretation.status = "FAILED"
            interpretation.error_message = str(exc)
            interpretation.metadata = {
                "error_metadata": exc.metadata,
                "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
            }
            interpretation.legal_disclaimer = LEGAL_DISCLAIMER_TEXT
            interpretation.save()
            cls._log_event(
                actor=actor,
                action=AuditLogAction.INTERPRETATION_FAILED,
                description=f"Interpretation failed for response {response.public_id}",
                response=response,
                severity=AuditLogSeverity.ERROR,
                extra={"error_code": exc.code, "error_metadata": exc.metadata},
            )
            return response

        response.interpretation_status = "COMPLETED"
        response.interpretation_error = ""
        response.interpreted_at = timezone.now()
        response.processing_status = "INTERPRETATION_COMPLETED"
        response.save(
            update_fields=[
                "interpretation_status",
                "interpretation_error",
                "interpreted_at",
                "processing_status",
                "updated_at",
            ]
        )

        interpretation.provider = result["provider"]
        interpretation.model = result["model"]
        interpretation.prompt_version = result["prompt_version"]
        interpretation.prompt_hash = result["prompt_hash"]
        interpretation.idempotency_key = idempotency_key
        interpretation.input_transcript_type = transcript_type
        interpretation.input_language = input_language
        interpretation.input_transcript = input_transcript
        interpretation.structured_output = result["structured_output"]
        interpretation.normalized_indicators = result["normalized"]
        interpretation.risk_flags = result["normalized"]["risk_flags"]
        interpretation.confidence_score = result["confidence_score"]
        interpretation.status = "COMPLETED"
        interpretation.error_message = ""
        interpretation.metadata = {
            **result["metadata"],
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
        }
        interpretation.interpreted_at = response.interpreted_at
        interpretation.legal_disclaimer = LEGAL_DISCLAIMER_TEXT
        interpretation.save()

        cls._log_event(
            actor=actor,
            action=AuditLogAction.INTERPRETATION_COMPLETED,
            description=f"Interpretation completed for response {response.public_id}",
            response=response,
            extra={
                "provider": interpretation.provider,
                "model": interpretation.model,
                "prompt_version": interpretation.prompt_version,
                "prompt_hash": interpretation.prompt_hash,
                "confidence_score": str(interpretation.confidence_score) if interpretation.confidence_score is not None else None,
            },
        )
        return response

    @classmethod
    @transaction.atomic
    def prepare_evaluation_input(cls, *, response, actor=None, force=False, idempotency_key=""):
        if not settings.ENABLE_RULE_INPUT_PREPARATION:
            raise AIProcessingConfigurationError(
                "Rule input preparation is disabled",
                code="rule_input_preparation_disabled",
            )
        if response.interpretation_status != "COMPLETED":
            raise AIProcessingError(
                "Interpretation must complete before evaluation input preparation",
                code="interpretation_required",
            )
        if hasattr(response, "evaluation_input_artifact") and not force:
            response.processing_status = "RULE_INPUT_PREPARED"
            response.save(update_fields=["processing_status", "updated_at"])
            return response

        cls._log_event(
            actor=actor,
            action=AuditLogAction.RULE_INPUT_PREPARATION_STARTED,
            description=f"Rule input preparation started for response {response.public_id}",
            response=response,
        )

        interpretation = response.ai_interpretation
        payload = EvaluationInputBuilderService.build(response=response, interpretation=interpretation)
        artifact, _ = EvaluationInputArtifact.objects.get_or_create(
            response=response,
            defaults={
                "session": response.session,
                "question": response.question,
            },
        )
        artifact.session = response.session
        artifact.question = response.question
        artifact.competency_code = payload["competency_code"]
        artifact.idempotency_key = idempotency_key
        artifact.expected_indicators = payload["expected_indicators"]
        artifact.observed_indicators = payload["observed_indicators"]
        artifact.missing_indicators = payload["missing_indicators"]
        artifact.risk_flags = payload["risk_flags"]
        artifact.language_notes = payload["language_notes"]
        artifact.source_interpretation_status = interpretation.status
        artifact.requires_human_review = payload["requires_human_review"]
        artifact.review_reason = payload["review_reason"]
        artifact.legal_disclaimer = payload["legal_disclaimer"]
        artifact.metadata = payload["metadata"]
        artifact.prepared_at = timezone.now()
        artifact.save()

        response.processing_status = "RULE_INPUT_PREPARED"
        response.save(update_fields=["processing_status", "updated_at"])
        cls._log_event(
            actor=actor,
            action=AuditLogAction.RULE_INPUT_PREPARATION_COMPLETED,
            description=f"Rule input preparation completed for response {response.public_id}",
            response=response,
            extra={"artifact_id": str(artifact.public_id)},
        )
        if artifact.requires_human_review:
            cls._log_event(
                actor=actor,
                action=AuditLogAction.AI_PROCESSING_REQUIRES_HUMAN_REVIEW,
                description=f"AI processing flagged response {response.public_id} for human review",
                response=response,
                extra={"review_reason": artifact.review_reason},
            )
        return response

    @classmethod
    @transaction.atomic
    def process_response_ai(
        cls,
        *,
        response,
        actor=None,
        force=False,
        target_override="",
        idempotency_key="",
    ):
        resolved_idempotency_key = cls._resolve_idempotency_key(response=response, idempotency_key=idempotency_key)
        response.processing_status = "TRANSCRIPT_READY"
        response.ai_processing_idempotency_key = resolved_idempotency_key
        response.save(update_fields=["processing_status", "ai_processing_idempotency_key", "updated_at"])
        cls._log_event(
            actor=actor,
            action=AuditLogAction.AI_PROCESSING_STARTED,
            description=f"AI processing started for response {response.public_id}",
            response=response,
            extra={"idempotency_key": resolved_idempotency_key},
        )
        cls.translate_response(
            response=response,
            actor=actor,
            force=force,
            target_override=target_override,
            idempotency_key=resolved_idempotency_key,
        )
        # A translation failure no longer stops the pipeline here -
        # interpret_response falls back to the original-language transcript
        # via _resolve_interpretation_input, and EvaluationInputBuilderService
        # flags the resulting artifact for human review instead.
        interpreted = cls.interpret_response(
            response=response,
            actor=actor,
            force=force,
            idempotency_key=resolved_idempotency_key,
        )
        if interpreted.interpretation_status == "FAILED":
            return interpreted
        prepared = cls.prepare_evaluation_input(
            response=response,
            actor=actor,
            force=force,
            idempotency_key=resolved_idempotency_key,
        )
        prepared.processing_status = "PROCESSING_COMPLETED"
        prepared.save(update_fields=["processing_status", "updated_at"])
        cls._log_event(
            actor=actor,
            action=AuditLogAction.AI_PROCESSING_COMPLETED,
            description=f"AI processing completed for response {response.public_id}",
            response=response,
            extra={"idempotency_key": resolved_idempotency_key},
        )
        return prepared

    @classmethod
    def auto_process_response_ai(
        cls,
        *,
        response,
        actor=None,
        target_override="",
    ):
        if settings.ENABLE_ASYNC_AI_PROCESSING and settings.AZURE_QUEUE_CONNECTION_STRING:
            try:
                _, updated = cls.queue_process_response_ai(
                    response=response,
                    actor=actor,
                    force=False,
                    target_override=target_override,
                )
                return updated
            except Exception:
                pass
        if not cls._sync_auto_processing_is_configured(response=response, target_override=target_override):
            return response
        return cls.process_response_ai(
            response=response,
            actor=actor,
            force=False,
            target_override=target_override,
        )

    @classmethod
    def _sync_auto_processing_is_configured(cls, *, response, target_override=""):
        provider = (settings.AI_INTERPRETATION_PROVIDER or "").upper()
        if provider == "OPENAI" and not settings.OPENAI_API_KEY:
            return False
        if provider == "GEMINI" and not settings.GEMINI_API_KEY:
            return False

        source_language = (
            response.transcript_language or response.session.stt_language_code or response.session.candidate_language
        )
        target_language = target_override or response.session.translation_target or source_language
        if source_language != target_language:
            translation_provider = (settings.TRANSLATION_PROVIDER or "").upper()
            if translation_provider == "GOOGLE" and not settings.GOOGLE_TRANSLATE_API_KEY:
                return False
        return True

    @classmethod
    @transaction.atomic
    def queue_process_response_ai(
        cls,
        *,
        response,
        actor=None,
        force=False,
        target_override="",
        idempotency_key="",
    ):
        if not settings.ENABLE_ASYNC_AI_PROCESSING:
            raise AIProcessingConfigurationError(
                "Async AI processing is disabled",
                code="async_ai_processing_disabled",
            )

        resolved_idempotency_key = cls._resolve_idempotency_key(
            response=response,
            idempotency_key=idempotency_key,
            async_execution=True,
        )
        existing_job = cls._get_async_job(response, idempotency_key=resolved_idempotency_key)
        if existing_job and existing_job.status in {"QUEUED", "PROCESSING", "COMPLETED"} and not force:
            response.ai_processing_idempotency_key = resolved_idempotency_key
            response.save(update_fields=["ai_processing_idempotency_key", "updated_at"])
            return existing_job, response

        job, _ = AIProcessingJob.objects.get_or_create(
            response=response,
            idempotency_key=resolved_idempotency_key,
            defaults={
                "session": response.session,
                "question": response.question,
                "job_type": "PROCESS_AI",
            },
        )
        job.session = response.session
        job.question = response.question
        job.job_type = "PROCESS_AI"
        job.status = "PENDING"
        job.error_message = ""
        job.metadata = {
            "force": force,
            "target_override": target_override,
            "legal_disclaimer": LEGAL_DISCLAIMER_TEXT,
        }
        job.save()

        enqueue_result = enqueue_background_job(
            "PROCESS_AI_RESPONSE",
            {
                "response_id": str(response.public_id),
                "idempotency_key": resolved_idempotency_key,
                "force": force,
                "target_override": target_override,
            },
        )
        if not enqueue_result.get("queued"):
            job.status = "FAILED"
            job.error_message = enqueue_result.get("reason", "Async queueing failed")
            job.metadata = {
                **job.metadata,
                "enqueue_result": enqueue_result,
            }
            job.save(update_fields=["status", "error_message", "metadata", "updated_at"])
            raise AIProcessingConfigurationError(
                "Async AI processing queue is not configured",
                code="async_queue_not_configured",
                metadata=enqueue_result,
            )

        job.status = "QUEUED"
        job.queue_name = enqueue_result.get("queue", "")
        job.queue_message_id = enqueue_result.get("message_id", "")
        job.metadata = {
            **job.metadata,
            "enqueue_result": enqueue_result,
        }
        job.save(update_fields=["status", "queue_name", "queue_message_id", "metadata", "updated_at"])

        response.processing_status = "QUEUED"
        response.ai_processing_idempotency_key = resolved_idempotency_key
        response.save(update_fields=["processing_status", "ai_processing_idempotency_key", "updated_at"])
        cls._log_event(
            actor=actor,
            action=AuditLogAction.AI_PROCESSING_QUEUED,
            description=f"AI processing queued for response {response.public_id}",
            response=response,
            extra={
                "idempotency_key": resolved_idempotency_key,
                "queue_name": job.queue_name,
                "queue_message_id": job.queue_message_id,
            },
        )
        return job, response

    @classmethod
    @transaction.atomic
    def run_async_job(cls, *, job, actor=None):
        if job.status == "COMPLETED":
            cls._finalize_session_if_ready(job.session, actor=actor)
            return job.response
        job.status = "PROCESSING"
        job.started_at = timezone.now()
        job.error_message = ""
        job.save(update_fields=["status", "started_at", "error_message", "updated_at"])
        response = job.response
        updated_response = cls.process_response_ai(
            response=response,
            actor=actor,
            force=bool(job.metadata.get("force")),
            target_override=job.metadata.get("target_override", ""),
            idempotency_key=job.idempotency_key,
        )
        job.status = "COMPLETED" if updated_response.processing_status == "PROCESSING_COMPLETED" else "FAILED"
        job.completed_at = timezone.now()
        if job.status == "FAILED":
            job.error_message = updated_response.interpretation_error or updated_response.translation_error
        job.save(update_fields=["status", "completed_at", "error_message", "updated_at"])
        cls._finalize_session_if_ready(job.session, actor=actor)
        return updated_response

    @classmethod
    def _finalize_session_if_ready(cls, session, actor=None):
        if session.status != "COMPLETED":
            return
        from api.sessions.services import InterviewSessionService

        try:
            InterviewSessionService.generate_completed_session_outputs(session, actor=actor)
        except Exception:
            # Output generation must not cause an already completed AI job to
            # be retried or poison-queued. The session completion audit path
            # records scoring/report failures when an actor is available.
            return

    @classmethod
    def get_response_status_payload(cls, response):
        translation = getattr(response, "translation_artifact", None)
        interpretation = getattr(response, "ai_interpretation", None)
        evaluation_input = getattr(response, "evaluation_input_artifact", None)
        async_job = cls._get_async_job(response, idempotency_key=response.ai_processing_idempotency_key)
        return {
            "candidate_response_id": str(response.public_id),
            "session_id": str(response.session.public_id),
            "question_id": str(response.question.public_id),
            "translation_status": response.translation_status,
            "interpretation_status": response.interpretation_status,
            "processing_status": response.processing_status,
            "ai_processing_idempotency_key": response.ai_processing_idempotency_key,
            "translation": translation,
            "interpretation": interpretation,
            "evaluation_input": evaluation_input,
            "async_job": async_job,
        }

    @classmethod
    def get_session_summary_payload(cls, session):
        responses = (
            CandidateResponse.objects.filter(session=session)
            .select_related("translation_artifact", "ai_interpretation", "evaluation_input_artifact", "question")
            .order_by("question__question_order", "created_at")
        )
        items = []
        for response in responses:
            items.append(
                {
                    "candidate_response_id": str(response.public_id),
                    "question_id": str(response.question.public_id),
                    "question_order": response.question.question_order,
                    "translation_status": response.translation_status,
                    "interpretation_status": response.interpretation_status,
                    "processing_status": response.processing_status,
                    "rule_input_prepared": hasattr(response, "evaluation_input_artifact"),
                    "requires_human_review": getattr(
                        getattr(response, "evaluation_input_artifact", None),
                        "requires_human_review",
                        False,
                    ),
                }
            )
        completed = bool(items) and all(
            item["processing_status"] == "PROCESSING_COMPLETED" for item in items
        )
        return {
            "session_id": str(session.public_id),
            "completed": completed,
            "responses": items,
        }
