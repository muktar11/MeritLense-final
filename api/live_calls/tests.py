import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock
from django.test import override_settings
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from api.accounts.models import User
from api.candidates.models import Candidate
from api.core.constants import EvaluationType, InterviewSessionStatus
from api.evaluations.models import Evaluation
from api.interviews.models import InterviewConfiguration
from api.sessions.models import InterviewSession

from .auth import read_socket_ticket
from .consumers import LiveCallConsumer
from .models import LiveCallParticipant, LiveCallSession
from .services import update_participant_presence


@override_settings(
    WEBRTC_STUN_URLS=["stun:stun.example.test:3478"],
    WEBRTC_TURN_URLS=["turn:turn.example.test:3478"],
    WEBRTC_TURN_USERNAME="user",
    WEBRTC_TURN_CREDENTIAL="secret",
)
class LiveCallApiTests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="live-owner@example.test", password="pass", first_name="Live", last_name="Owner"
        )
        candidate = Candidate.objects.create(
            first_name="Candidate", last_name="One", email="candidate@example.test",
            passport_id="LIVE-1", job_role="NA", core_skills="care",
            passport_document="candidate/test.pdf", created_by=self.owner,
        )
        config = InterviewConfiguration.objects.create(role_name="Nanny", role_code="nanny")
        self.session = InterviewSession.objects.create(
            candidate=candidate, config=config, role_name="Nanny", created_by=self.owner,
            scheduled_start_at=timezone.now(), expires_at=timezone.now() + timezone.timedelta(hours=2),
        )

    def test_owner_and_candidate_join_same_linked_call(self):
        self.client.force_authenticate(self.owner)
        owner_response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        self.assertEqual(owner_response.status_code, 200)
        self.assertEqual(owner_response.data["role"], "EVALUATOR")
        self.assertTrue(owner_response.data["media"]["original_remote_audio_muted"])
        claims = read_socket_ticket(owner_response.data["websocket_ticket"], 60)
        self.assertEqual(claims["role"], "EVALUATOR")

        self.client.force_authenticate(user=None)
        candidate_response = self.client.post(
            f"/api/v1/live-calls/sessions/{self.session.public_id}/join",
            {"token": self.session.access_token}, format="json",
        )
        self.assertEqual(candidate_response.status_code, 200)
        self.assertEqual(candidate_response.data["role"], "CANDIDATE")
        self.assertEqual(LiveCallSession.objects.count(), 1)
        self.assertEqual(LiveCallParticipant.objects.count(), 2)

    def test_join_before_early_join_window_reports_scheduled_start_time(self):
        # A join attempt more than LIVE_CALL_EARLY_JOIN_MINUTES before the
        # scheduled start used to just say "not open yet" with no timing
        # info at all, leaving the candidate/evaluator with no way to know
        # when to come back.
        self.session.scheduled_start_at = timezone.now() + timezone.timedelta(hours=12)
        self.session.save(update_fields=["scheduled_start_at"])

        self.client.force_authenticate(self.owner)
        response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["detail"], "The live call is not open yet")
        self.assertEqual(response.data["scheduled_start_at"], self.session.scheduled_start_at.isoformat())

    def test_join_response_includes_linked_evaluation_id(self):
        evaluation = Evaluation.objects.create(
            session=self.session,
            candidate=self.session.candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(hours=1),
            duration_minutes=45,
            created_by=self.owner,
        )
        self.client.force_authenticate(self.owner)
        response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["call"]["evaluation_id"], str(evaluation.public_id))

    def test_join_response_evaluation_id_is_null_without_a_linked_evaluation(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["call"]["evaluation_id"])

    def test_each_participant_can_set_independent_languages(self):
        self.client.force_authenticate(self.owner)
        self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        response = self.client.put(
            f"/api/v1/live-calls/sessions/{self.session.public_id}/languages",
            {"input_language": "ar-SA", "output_language": "am-ET"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        participant = LiveCallParticipant.objects.get(role="EVALUATOR")
        self.assertEqual(participant.input_language, "ar-SA")
        self.assertEqual(participant.output_language, "am-ET")

    def test_unrelated_user_cannot_join(self):
        stranger = User.objects.create_user(
            email="stranger@example.test", password="pass", first_name="No", last_name="Access"
        )
        self.client.force_authenticate(stranger)
        response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        self.assertEqual(response.status_code, 403)

    @override_settings(WEBRTC_TURN_SECRET="turn-rest-secret")
    def test_join_issues_expiring_turn_rest_credentials(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        turn = response.data["ice_servers"][1]
        self.assertRegex(turn["username"], r"^\d+:[0-9a-f-]+$")
        self.assertNotEqual(turn["credential"], "secret")


@override_settings(
    WEBRTC_STUN_URLS=["stun:stun.example.test:3478"],
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    # The provider call itself is mocked; a key only has to be present so the
    # service doesn't refuse as unconfigured on machines without a .env.
    STT_API_KEY="test-stt-key",
)
class LiveCallSegmentViewTests(APITestCase):
    """The STT provider (Whisper) doesn't recognize every language this app
    offers - for those, and for languages it genuinely misdetects (e.g.
    Punjabi as Hindi), it silently returns *a* transcript in the wrong
    language rather than erroring. A candidate speaking Amharic could get
    an inconsistent, wrong-language "translation" every single turn with no
    indication anything was wrong. These tests cover the fix: reject a
    segment outright when the provider's own detected language doesn't
    plausibly match what the speaker selected, instead of translating and
    broadcasting it as if it were reliable."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="segment-owner@example.test", password="pass", first_name="Segment", last_name="Owner"
        )
        candidate = Candidate.objects.create(
            first_name="Segment", last_name="Candidate", email="segment-candidate@example.test",
            passport_id="LIVE-SEG-1", job_role="NA", core_skills="care",
            passport_document="candidate/segment.pdf", created_by=self.owner,
        )
        config = InterviewConfiguration.objects.create(role_name="Nanny", role_code="nanny")
        self.session = InterviewSession.objects.create(
            candidate=candidate, config=config, role_name="Nanny", created_by=self.owner,
            scheduled_start_at=timezone.now(), expires_at=timezone.now() + timezone.timedelta(hours=2),
            status=InterviewSessionStatus.IN_PROGRESS,
        )
        self.client.force_authenticate(self.owner)
        self.client.post(f"/api/v1/live-calls/sessions/{self.session.public_id}/join")
        self.client.force_authenticate(user=None)
        self.client.post(
            f"/api/v1/live-calls/sessions/{self.session.public_id}/join",
            {"token": self.session.access_token}, format="json",
        )
        candidate_participant = LiveCallParticipant.objects.get(role="CANDIDATE")
        candidate_participant.input_language = "am-ET"
        candidate_participant.output_language = "en-US"
        candidate_participant.save(update_fields=["input_language", "output_language"])

    def _post_segment_as_candidate(self, *, stt_response):
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile

        class FakeSTTResponse:
            status_code = 200
            headers = {}

            def json(self):
                return stt_response

            def raise_for_status(self):
                pass

        self.client.force_authenticate(user=None)
        with patch("api.interviews.voice_services.requests.post", return_value=FakeSTTResponse()):
            return self.client.post(
                f"/api/v1/live-calls/sessions/{self.session.public_id}/segments",
                {"audio": SimpleUploadedFile("turn.webm", b"audio-bytes", content_type="audio/webm")},
                format="multipart",
                HTTP_AUTHORIZATION="",
                QUERY_STRING=f"token={self.session.access_token}",
            )

    def test_segment_is_rejected_when_detected_language_does_not_match(self):
        response = self._post_segment_as_candidate(
            stt_response={"text": "sәlam", "language": "arabic", "segments": []}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "stt_language_mismatch")

    def test_segment_succeeds_when_detected_language_matches(self):
        # Amharic itself never matches (see WHISPER_DETECTED_LANGUAGE_NAMES) -
        # this proves the check isn't just always-rejecting by using a
        # participant whose selected language the provider does recognize.
        LiveCallParticipant.objects.filter(role="CANDIDATE").update(input_language="en-US")
        response = self._post_segment_as_candidate(
            stt_response={"text": "hello there", "language": "english", "segments": []}
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["segment"]["original_text"], "hello there")

    @override_settings(AZURE_SPEECH_KEY="test-azure-key", AZURE_SPEECH_REGION="test-region", STT_AZURE_LANGUAGES=["am"])
    def test_segment_succeeds_for_azure_routed_language_without_mismatch_check(self):
        # detected_language_matches() is Whisper-specific and must not apply
        # to an Azure-routed transcript - the candidate's am-ET language
        # (set in setUp) is one of the languages Whisper can't handle, so
        # this only succeeds if the segment view correctly skips the
        # mismatch check for provider == "AZURE".
        from unittest.mock import patch

        with patch("api.interviews.voice_services.SpeechToTextService._transcode_to_wav", return_value=b"wav-bytes"):
            response = self._post_segment_as_candidate(
                stt_response={
                    "RecognitionStatus": "Success",
                    "DisplayText": "selam endet neh",
                    "NBest": [{"Confidence": 0.84}],
                }
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["segment"]["original_text"], "selam endet neh")


@override_settings(
    WEBRTC_STUN_URLS=["stun:stun.example.test:3478"],
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class LiveCallConversationTests(APITestCase):
    """Scheduled interview screen: typed turns, the interview-guide
    competency tag, the saved conversation and the evaluator-only guide."""

    def setUp(self):
        from unittest.mock import patch

        self.owner = User.objects.create_user(
            email="conv-owner@example.test", password="pass", first_name="Conv", last_name="Owner"
        )
        candidate = Candidate.objects.create(
            first_name="Conv", last_name="Candidate", email="conv-candidate@example.test",
            passport_id="LIVE-CONV-1", job_role="NA", core_skills="care",
            passport_document="candidate/conv.pdf", created_by=self.owner,
        )
        config = InterviewConfiguration.objects.create(role_name="Nanny", role_code="nanny")
        self.session = InterviewSession.objects.create(
            candidate=candidate, config=config, role_name="Nanny", created_by=self.owner,
            scheduled_start_at=timezone.now(), expires_at=timezone.now() + timezone.timedelta(hours=2),
            status=InterviewSessionStatus.IN_PROGRESS,
        )
        self.base = f"/api/v1/live-calls/sessions/{self.session.public_id}"
        self.client.force_authenticate(self.owner)
        self.client.post(f"{self.base}/join")
        self.client.force_authenticate(user=None)
        self.client.post(f"{self.base}/join", {"token": self.session.access_token}, format="json")
        for target, value in (
            ("api.live_calls.views.TranslationService.translate", {"translated_text": "مرحبا"}),
            ("api.live_calls.views.TextToSpeechService.synthesize", {"audio_bytes": b"mp3", "mime_type": "audio/mpeg"}),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _as_evaluator(self, data):
        self.client.force_authenticate(self.owner)
        return self.client.post(f"{self.base}/segments", data, format="json")

    def _as_candidate(self, data):
        self.client.force_authenticate(user=None)
        return self.client.post(f"{self.base}/segments?token={self.session.access_token}", data, format="json")

    def test_typed_turn_is_translated_and_saved_with_the_guide_competency(self):
        from .models import LiveCallSegment

        response = self._as_evaluator({"text": "What would you do after a fall?", "competency": "safety_awareness"})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["segment"]["input_mode"], "TEXT")
        self.assertEqual(response.data["segment"]["translated_text"], "مرحبا")
        saved = LiveCallSegment.objects.get()
        self.assertEqual((saved.speaker_role, saved.competency), ("EVALUATOR", "safety_awareness"))

    def test_candidate_turn_takes_the_competency_of_the_question_it_answers(self):
        from unittest.mock import patch

        self._as_evaluator({"text": "How do you keep the kitchen clean?", "competency": "hygiene"})
        with patch("api.live_calls.views.InterviewSessionService.get_or_activate_current_question", return_value=(None, True)):
            response = self._as_candidate({"text": "I wipe surfaces and wash my hands."})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["segment"]["competency"], "hygiene")

    def test_rejects_an_empty_turn_and_an_unknown_competency(self):
        self.assertEqual(self._as_evaluator({"text": "  "}).status_code, 400)
        self.assertEqual(self._as_evaluator({"text": "Hi", "competency": "charisma"}).status_code, 400)

    def test_conversation_lists_saved_turns_for_both_participants(self):
        self._as_evaluator({"text": "First question", "competency": "communication"})

        self.client.force_authenticate(user=None)
        candidate_view = self.client.get(f"{self.base}/conversation?token={self.session.access_token}")
        self.client.force_authenticate(self.owner)
        evaluator_view = self.client.get(f"{self.base}/conversation")

        self.assertEqual(candidate_view.status_code, 200)
        self.assertEqual([item["original_text"] for item in evaluator_view.data], ["First question"])
        self.assertNotIn("translated_audio", evaluator_view.data[0])

    def test_guide_is_evaluator_only(self):
        self.client.force_authenticate(user=None)
        denied = self.client.get(f"{self.base}/guide?token={self.session.access_token}")
        self.client.force_authenticate(self.owner)
        allowed = self.client.get(f"{self.base}/guide")

        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(
            [item["key"] for item in allowed.data["competencies"]],
            ["safety_awareness", "hygiene", "communication", "task_execution", "behavior_integrity"],
        )
        self.assertEqual(allowed.data["candidate"]["name"], "Conv Candidate")

    def test_guide_gives_each_question_its_approved_listen_for_points(self):
        from api.core.constants import InterviewEvaluationTier, QuestionDifficulty, QuestionLifecycleStatus
        from api.questions.models import QuestionTemplate
        from api.sessions.models import SessionQuestion

        template = QuestionTemplate.objects.create(
            role_name="Nanny", role_code="nanny", question_code="NA-SAF-901", question_version="1.0",
            question_status=QuestionLifecycleStatus.ACTIVE, domain="Safety", skill_tag="safety_awareness",
            skill="Safety Awareness", sequence_number=1, difficulty=QuestionDifficulty.MEDIUM,
            question_text="A child has a fever. What do you do?", question_type="safety", question_format="SCENARIO",
            language="EN", scoring_type="0/3/5", difficulty_score=2, estimated_time_seconds=60,
            expected_answer_type="multi_step", evaluation_tier=InterviewEvaluationTier.FULL, rubric_version="v2.0",
            question_set_version="v1.2", critical_question=False, is_active=True,
            expected_steps=["Check the temperature", "Inform the parent", " "],
        )
        SessionQuestion.objects.create(
            session=self.session, question_template=template, question_text=template.question_text,
            domain=template.domain, skill=template.skill_tag, difficulty=template.difficulty, question_order=1,
            status="PENDING", is_mandatory=True,
        )
        self.client.force_authenticate(self.owner)
        guide = self.client.get(f"{self.base}/guide").data

        safety = next(item for item in guide["competencies"] if item["key"] == "safety_awareness")
        self.assertEqual(safety["questions"][0]["listen_for"], ["Check the temperature", "Inform the parent"])
        # Private guidance never reaches the conversation the candidate sees.
        self.client.force_authenticate(user=None)
        conversation = self.client.get(f"{self.base}/conversation?token={self.session.access_token}").data
        self.assertNotIn("Inform the parent", json.dumps(conversation))


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    AZURE_SPEECH_KEY="test-key",
    AZURE_SPEECH_REGION="test-region",
)
class LiveCallWebSocketTests(TransactionTestCase):
    def setUp(self):
        owner = User.objects.create_user(
            email="socket-owner@example.test", password="pass", first_name="Socket", last_name="Owner"
        )
        candidate = Candidate.objects.create(
            first_name="Socket", last_name="Candidate", email="socket-candidate@example.test",
            passport_id="LIVE-WS-1", job_role="NA", core_skills="care",
            passport_document="candidate/socket.pdf", created_by=owner,
        )
        config = InterviewConfiguration.objects.create(role_name="Nanny", role_code="nanny")
        session = InterviewSession.objects.create(
            candidate=candidate, config=config, role_name="Nanny", created_by=owner,
            scheduled_start_at=timezone.now(), expires_at=timezone.now() + timezone.timedelta(hours=2),
        )
        self.call = LiveCallSession.objects.create(interview_session=session)
        LiveCallParticipant.objects.create(
            call=self.call, role="EVALUATOR", user=owner,
            input_language="ar-SA", output_language="ar-SA",
        )
        LiveCallParticipant.objects.create(
            call=self.call, role="CANDIDATE",
            input_language="am-ET", output_language="en-US",
        )

    def test_signaling_audio_routing_and_reconnect_state(self):
        asyncio.run(self._exercise_protocol())
        evaluator = self.call.participants.get(role="EVALUATOR")
        candidate = self.call.participants.get(role="CANDIDATE")
        update_participant_presence(evaluator.pk, True)
        update_participant_presence(candidate.pk, True)
        self.call.refresh_from_db()
        self.assertEqual(self.call.state, LiveCallSession.STATE_ACTIVE)
        update_participant_presence(evaluator.pk, False)
        self.call.refresh_from_db()
        self.assertEqual(self.call.state, LiveCallSession.STATE_RECONNECTING)

    def test_finish_connect_does_not_start_realtime_translation_pipeline(self):
        async def run_test():
            consumer = LiveCallConsumer()
            consumer.role = "EVALUATOR"
            consumer.channel_name = "test-channel"
            consumer.participant = Mock(pk=123)
            consumer.group_name = f"live_call_{self.call.public_id}"
            consumer.channel_layer = Mock()
            consumer.channel_layer.group_send = AsyncMock()
            consumer.send = AsyncMock()
            consumer._peer_status = AsyncMock(return_value=None)
            consumer._translation_preferences = AsyncMock(return_value=None)
            consumer._set_connected = AsyncMock()

            await consumer._finish_connect()

            consumer.channel_layer.group_send.assert_awaited_once()
            consumer.send.assert_not_called()

        asyncio.run(run_test())

    async def _exercise_protocol(self):
        evaluator = LiveCallConsumer()
        evaluator.role = "EVALUATOR"
        evaluator.channel_name = "evaluator-channel"
        evaluator.group_name = f"live_call_{self.call.public_id}"
        evaluator.channel_layer = Mock()
        evaluator.channel_layer.group_send = AsyncMock()
        evaluator.send = AsyncMock()
        evaluator.pipeline = Mock()

        offer = {"type": "offer", "sdp": "test-sdp"}
        await evaluator.receive(text_data=json.dumps({"action": "offer", "data": offer}))
        evaluator.channel_layer.group_send.assert_awaited_once()
        relayed = evaluator.channel_layer.group_send.await_args.args[1]
        self.assertEqual(relayed["payload"], {"event": "offer", "data": offer})

        await evaluator.receive(bytes_data=b"\x01\x00" * 160)
        error = json.loads(evaluator.send.await_args.kwargs["text_data"])
        self.assertEqual(error["event"], "error")
        self.assertIn("Manual translation mode is active", error["detail"])

        evaluator.role = "CANDIDATE"
        await evaluator.translation_audio({
            "sender_role": "EVALUATOR", "audio": b"mp3-data"
        })
        audio = json.loads(evaluator.send.await_args.kwargs["text_data"])
        self.assertEqual(audio["event"], "translated_audio")
        self.assertEqual(base64.b64decode(audio["audio"]), b"mp3-data")
        self.assertNotIn("text", audio)
