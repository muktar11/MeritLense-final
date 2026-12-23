class Roles:
    SUPERADMIN = "SUPERADMIN"
    ADMIN = "ADMIN"
    B2B = "B2B"
    B2C = "B2C"
    B2B_TEAM_MEMBER = "B2B_TEAM_MEMBER"
    CANDIDATE = "CANDIDATE"

    CHOICES = [
        (SUPERADMIN, "Super Admin"),
        (ADMIN, "Admin"),
        (B2B, "B2B Company"),
        (B2C, "B2C Individual"),
        (B2B_TEAM_MEMBER, "B2B Team Member"),
        (CANDIDATE, "Candidate"),
    ]


class InterviewSessionStatus:
    CREATED = "CREATED"
    VERIFICATION_PENDING = "VERIFICATION_PENDING"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"

    CHOICES = [
        (CREATED, "Created"),
        (VERIFICATION_PENDING, "Verification Pending"),
        (READY, "Ready"),
        (IN_PROGRESS, "In Progress"),
        (PAUSED, "Paused"),
        (COMPLETED, "Completed"),
        (FAILED, "Failed"),
        (EXPIRED, "Expired"),
        (CANCELLED, "Cancelled"),
    ]


class SessionQuestionStatus:
    PENDING = "PENDING"
    ASKED = "ASKED"
    ANSWERED = "ANSWERED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"

    CHOICES = [
        (PENDING, "Pending"),
        (ASKED, "Asked"),
        (ANSWERED, "Answered"),
        (SKIPPED, "Skipped"),
        (FAILED, "Failed"),
    ]


class CandidateResponseType:
    TEXT = "TEXT"
    VOICE = "VOICE"
    TASK = "TASK"

    CHOICES = [
        (TEXT, "Text"),
        (VOICE, "Voice"),
        (TASK, "Task"),
    ]


class SessionObservedTaskStatus:
    PENDING = "PENDING"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"

    CHOICES = [
        (PENDING, "Pending"),
        (READY, "Ready"),
        (IN_PROGRESS, "In Progress"),
        (COMPLETED, "Completed"),
        (FAILED, "Failed"),
        (REQUIRES_REVIEW, "Requires Review"),
    ]


class TaskObservationResultStatus:
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_REVIEW = "COMPLETED_WITH_REVIEW"
    INCOMPLETE = "INCOMPLETE"
    FAILED = "FAILED"

    CHOICES = [
        (COMPLETED, "Completed"),
        (COMPLETED_WITH_REVIEW, "Completed With Review"),
        (INCOMPLETE, "Incomplete"),
        (FAILED, "Failed"),
    ]


class InterviewEvaluationTier:
    FULL = "FULL"
    SCREENING = "SCREENING"
    BOTH = "BOTH"

    CHOICES = [
        (FULL, "Full Evaluation"),
        (SCREENING, "Screening"),
        (BOTH, "Both"),
    ]


class PackageAudience:
    B2C = "B2C"
    B2B = "B2B"
    BOTH = "BOTH"

    CHOICES = [
        (B2C, "B2C"),
        (B2B, "B2B"),
        (BOTH, "Both"),
    ]


class CoverageLevel:
    SCREENING = "SCREENING"
    PARTIAL = "PARTIAL"
    FULL = "FULL"

    CHOICES = [
        (SCREENING, "Screening"),
        (PARTIAL, "Partial"),
        (FULL, "Full"),
    ]


class InterviewQuestionType:
    SAFETY = "safety"
    INTEGRITY = "integrity"
    BEHAVIORAL = "behavioral"
    COMMUNICATION = "communication"
    SITUATIONAL = "situational"
    SCENARIO = "scenario"
    KNOWLEDGE = "knowledge"

    CHOICES = [
        (SAFETY, "Safety"),
        (INTEGRITY, "Integrity"),
        (BEHAVIORAL, "Behavioral"),
        (COMMUNICATION, "Communication"),
        (SITUATIONAL, "Situational"),
        (SCENARIO, "Scenario"),
        (KNOWLEDGE, "Knowledge"),
    ]


class InterviewQuestionFormat:
    TEXT = "TEXT"
    SCENARIO = "SCENARIO"
    TASK = "TASK"

    CHOICES = [
        (TEXT, "Text"),
        (SCENARIO, "Scenario"),
        (TASK, "Task"),
    ]


class QuestionLifecycleStatus:
    ACTIVE = "active"
    DRAFT = "draft"
    DEPRECATED = "deprecated"
    ARCHIVED = "archived"

    CHOICES = [
        (ACTIVE, "Active"),
        (DRAFT, "Draft"),
        (DEPRECATED, "Deprecated"),
        (ARCHIVED, "Archived"),
    ]


class ExpectedAnswerType:
    SHORT = "short"
    STRUCTURED = "structured"
    MULTI_STEP = "multi_step"

    CHOICES = [
        (SHORT, "Short"),
        (STRUCTURED, "Structured"),
        (MULTI_STEP, "Multi Step"),
    ]


class QuestionDifficulty:
    EASY = "EASY"
    MEDIUM = "MEDIUM"
    HARD = "HARD"

    CHOICES = [
        (EASY, "Easy"),
        (MEDIUM, "Medium"),
        (HARD, "Hard"),
    ]


class IdentityVerificationStatus:
    NOT_STARTED = "NOT_STARTED"
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"

    CHOICES = [
        (NOT_STARTED, "Not Started"),
        (PENDING, "Pending"),
        (VERIFIED, "Verified"),
        (FAILED, "Failed"),
    ]


class ReadinessStatus:
    PENDING = "PENDING"
    READY = "READY"
    NOT_READY = "NOT_READY"
    # Distinct from NOT_READY: the assessment didn't cover enough
    # competencies to make ANY readiness determination at all (see
    # Week6ScoringService._apply_evaluation_rollups and
    # certificate_services.minimum_required_dimensions_for_role) - NOT_READY means
    # "we have enough evidence and it says the candidate isn't ready";
    # INCOMPLETE means "we don't have enough evidence to say either way".
    INCOMPLETE = "INCOMPLETE"
    # All Required competencies have sufficient evidence and every Critical
    # one meets its threshold, but one or more Non-Critical Required
    # competencies is below threshold - a role-specific distinction that
    # only applies to roles configured with a Critical/Non-Critical split
    # (see certificate_services.ROLE_COMPETENCY_CONFIG); roles without one
    # never produce this status.
    PARTIALLY_READY = "PARTIALLY_READY"

    CHOICES = [
        (PENDING, "Pending"),
        (READY, "Ready"),
        (PARTIALLY_READY, "Partially Ready"),
        (NOT_READY, "Not Ready"),
        (INCOMPLETE, "Insufficient Evidence / Incomplete"),
    ]


class PackageRequestStatus:
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    PAID = "PAID"
    DENIED = "DENIED"

    CHOICES = [
        (PENDING, "Pending"),
        (APPROVED, "Approved - Awaiting Payment"),
        (PAID, "Paid"),
        (DENIED, "Denied"),
    ]


class PackageRequestBilling:
    ONE_TIME = "ONE_TIME"
    RECURRING = "RECURRING"

    CHOICES = [
        (ONE_TIME, "One-Time"),
        (RECURRING, "Recurring (Monthly)"),
    ]


class PackageRequestPaymentMethod:
    """How an approved PackageRequest was actually paid - STRIPE is set
    automatically once the Payment Link's payment is confirmed by webhook
    (PackageRequestService.activate_after_payment); BANK_TRANSFER is set
    only by a SuperAdmin/Ops manual confirmation
    (PackageRequestService.confirm_bank_transfer) - there is no automatic
    bank-transfer reconciliation."""
    STRIPE = "STRIPE"
    BANK_TRANSFER = "BANK_TRANSFER"

    CHOICES = [
        (STRIPE, "Stripe (Pay Online)"),
        (BANK_TRANSFER, "Bank Transfer"),
    ]


class EvaluationLayer:
    """Which of the three evaluation layers a scored competency counts
    toward. Final score = 50% Cognitive + 30% Behavioral + 20% Task
    Execution (per the AI Evaluation Framework spec) when a rule set's
    competencies are categorized; Week6ScoringService falls back to the
    flat score/max_score calculation for any rule set where none are."""

    COGNITIVE = "COGNITIVE"
    BEHAVIORAL = "BEHAVIORAL"
    TASK_EXECUTION = "TASK_EXECUTION"

    CHOICES = [
        (COGNITIVE, "Cognitive"),
        (BEHAVIORAL, "Behavioral"),
        (TASK_EXECUTION, "Task Execution"),
    ]

    # Plain ints (not Decimal) so this constants module stays import-free -
    # callers doing Decimal math convert with Decimal(str(weight)).
    WEIGHTS = {
        COGNITIVE: 50,
        BEHAVIORAL: 30,
        TASK_EXECUTION: 20,
    }


class AdminPermissions:
    USER_MANAGEMENT = "can_manage_users"
    COMPANY_VERIFICATION = "can_verify_companies"
    DOCUMENT_VERIFICATION = "can_verify_documents"
    FINANCIAL_ACCESS = "can_access_financial"
    REPORTS_ACCESS = "can_access_reports"
    
    CHOICES = [
        (USER_MANAGEMENT, "Staff Management"),
        (COMPANY_VERIFICATION, "Company Verification"),
        (DOCUMENT_VERIFICATION, "Document Verification"),
        (FINANCIAL_ACCESS, "Financial Access"),
        (REPORTS_ACCESS, "Reports Access"),
    ]


class DocumentStatus:
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    
    CHOICES = [
        (PENDING, "Pending"),
        (APPROVED, "Approved"),
        (REJECTED, "Rejected"),
    ]


class CompanyTeamPermissions:
    """The four granular, independently-enforced permissions a company
    admin can assign a team member at invite time (TeamMemberProfile.
    permissions). "Full Access" is deliberately not a stored value here -
    it's a frontend convenience that selects all four at once, so there's
    only ever one source of truth for what a member can actually do
    (checking all four, not a separate flag that could drift out of sync
    with them)."""
    ADD_CANDIDATES = "add_candidates"
    SET_EVALUATION = "set_evaluation"
    SET_SCORES = "set_scores"
    SET_PAYMENT = "set_payment"
    # Read-only: every assessment, report and certificate in the company,
    # not just the member's own candidates. It never grants a write - the
    # four above still decide what a member may change (Reviewer role).
    VIEW_RESULTS = "view_results"

    CHOICES = [
        (ADD_CANDIDATES, "Add Candidates"),
        (SET_EVALUATION, "Set Evaluation"),
        (SET_SCORES, "Set Scores"),
        (SET_PAYMENT, "Set Payment"),
        (VIEW_RESULTS, "View Company Results"),
    ]

    # The four write permissions. VIEW_RESULTS is deliberately not in here:
    # RequireFullTeamAccess checks ALL, and read access alone is not "full".
    ALL = [ADD_CANDIDATES, SET_EVALUATION, SET_SCORES, SET_PAYMENT]

class Languages:
    ENGLISH = "EN"
    ARABIC = "AR"
    AMHARIC = "AM"
    OROMO = "OM"
    FILIPINO = "FIL"
    CHINESE = "ZH"
    HINDI = "HI"
    URDU = "UR"
    BENGALI = "BN"
    TAMIL = "TA"
    TELUGU = "TE"
    MALAYALAM = "ML"
    PUNJABI = "PA"
    SINHALA = "SI"
    INDONESIAN = "ID"
    NEPALI = "NE"
    SWAHILI = "SW"
    VIETNAMESE = "VI"
    KHMER = "KM"
    BURMESE = "MY"
    TIGRINYA = "TI"
    SOMALI = "SO"
    AFAR = "AA"
    AKAN = "AK"
    LUGANDA = "LG"
    MALAGASY = "MG"

    CHOICES = [
        (ENGLISH, "English"),
        (ARABIC, "Arabic"),
        (AMHARIC, "Amharic"),
        (OROMO, "Afaan Oromo"),
        (FILIPINO, "Filipino"),
        (CHINESE, "Chinese"),
        (HINDI, "Hindi"),
        (URDU, "Urdu"),
        (BENGALI, "Bengali"),
        (TAMIL, "Tamil"),
        (TELUGU, "Telugu"),
        (MALAYALAM, "Malayalam"),
        (PUNJABI, "Punjabi"),
        (SINHALA, "Sinhala"),
        (INDONESIAN, "Indonesian"),
        (NEPALI, "Nepali"),
        (SWAHILI, "Swahili"),
        (VIETNAMESE, "Vietnamese"),
        (KHMER, "Khmer"),
        (BURMESE, "Burmese"),
        (TIGRINYA, "Tigrinya"),
        (SOMALI, "Somali"),
        (AFAR, "Afar"),
        (AKAN, "Twi (Akan)"),
        (LUGANDA, "Luganda"),
        (MALAGASY, "Malagasy"),
    ]


class JobRoles:
    SOFTWARE_ENGINEER = "SE"
    DATA_SCIENTIST = "DS"
    PRODUCT_MANAGER = "PM"
    MARKETING = "MK"
    SALES = "SL"
    HR = "HR"
    FINANCE = "FN"
    OTHER = "OT"

    CHOICES = [
        (SOFTWARE_ENGINEER, "Software Engineer"),
        (DATA_SCIENTIST, "Data Scientist"),
        (PRODUCT_MANAGER, "Product Manager"),
        (MARKETING, "Marketing"),
        (SALES, "Sales"),
        (HR, "Human Resources"),
        (FINANCE, "Finance"),
        (OTHER, "Other"),
    ]
    
class CandidateJobRoles:
    """Canonical roles for candidates and candidate evaluations.

    These are deliberately separate from ``JobRoles``, which describes the
    professional role of a MeritLense account holder.  Keeping evaluations on
    ``JobRoles`` allowed candidate records such as ``NA`` (Nanny) to be copied
    into a field whose declared choices only accepted values such as ``SE``.
    """
    NANNY = 'NA'
    DRIVER = 'DR'
    HOUSEKEEPER = 'HK'
    ELDERCOMPANION = 'EC'
    KITCHENASSISTANT = 'KA'
    MAINTAINANCEWORKER = 'MW'
    # 23 Dec 2026 (manager): the Add Candidate role list must offer every
    # role the platform assesses - the 21 governance-bank roles plus Cooking
    # (Household) = 22 - and no "Other". The six original codes keep their
    # values (existing candidates and evaluations store them) but now carry
    # the name of the bank they were already assessed against.
    NURSING_ASSISTANT = 'NS'
    HOME_CARE_ASSISTANT = 'HC'
    ELDERLY_MEDICAL_SUPPORT = 'EM'
    BASIC_PATIENT_SUPPORT = 'BP'
    SPECIAL_NEEDS_CAREGIVER = 'SN'
    HOTEL_HOUSEKEEPER = 'HH'
    FRONT_DESK_AGENT = 'FD'
    COMMERCIAL_CLEANER = 'CC'
    INDUSTRIAL_CLEANER = 'IC'
    SECURITY_GUARD = 'SG'
    EVENT_SECURITY = 'ES'
    WAREHOUSE_STAFF = 'WS'
    GENERAL_LABOR = 'GL'
    FARM_WORKER = 'FW'
    LIVESTOCK_SUPPORT = 'LS'
    COOKING = 'CK'
    # Legacy only: kept so old records still load; no longer selectable.
    OTHER = 'OT'

    CHOICES = [
        (HOUSEKEEPER, 'Housekeeper'),
        (COOKING, 'Cooking (Household)'),
        (NANNY, 'Child Caregiver'),
        (ELDERCOMPANION, 'Elderly Caregiver'),
        (SPECIAL_NEEDS_CAREGIVER, 'Special Needs Caregiver'),
        (NURSING_ASSISTANT, 'Nursing Assistant'),
        (HOME_CARE_ASSISTANT, 'Home Care Assistant'),
        (ELDERLY_MEDICAL_SUPPORT, 'Elderly Medical Support'),
        (BASIC_PATIENT_SUPPORT, 'Basic Patient Support'),
        (HOTEL_HOUSEKEEPER, 'Hotel Housekeeper'),
        (FRONT_DESK_AGENT, 'Front Desk Agent'),
        (KITCHENASSISTANT, 'Restaurant Staff'),
        (SECURITY_GUARD, 'Security Guard'),
        (EVENT_SECURITY, 'Event Security'),
        (COMMERCIAL_CLEANER, 'Commercial Cleaner'),
        (INDUSTRIAL_CLEANER, 'Industrial Cleaner'),
        (WAREHOUSE_STAFF, 'Warehouse Staff'),
        (DRIVER, 'Driver'),
        (GENERAL_LABOR, 'General Labor'),
        (MAINTAINANCEWORKER, 'Skilled Trades'),
        (FARM_WORKER, 'Farm Worker'),
        (LIVESTOCK_SUPPORT, 'Livestock Support'),
        (OTHER, 'Other'),
    ]

    # The roles a candidate can be given (everything but the legacy "Other").
    SELECTABLE = [choice[0] for choice in CHOICES[:-1]]  # all but OTHER (last)

    # Maps each candidate role code to the InterviewConfiguration.role_name it
    # should be evaluated against. Matching used to rely on an exact string
    # comparison between this CHOICES label and InterviewConfiguration.role_name,
    # which silently found zero configs for EC/KA/MW/OT (no interview package
    # is literally named "Elder Companion", "Kitchen Assistant", "Maintenance
    # Worker" or "Other"), blocking evaluation scheduling for those roles in
    # production. None means no interview package covers this role and
    # scheduling should be blocked with a clear message rather than silently
    # assessed against an unrelated rubric - see product decisions recorded
    # 2026-09-08 (EC -> Elderly Caregiver; KA -> Restaurant Staff as a
    # temporary stand-in pending dedicated Kitchen Assistant content; OT ->
    # blocked, "Other" can't be meaningfully assessed by a fixed rubric).
    #
    # Each value lists role names in order of preference. The governance
    # question bank (v1.2, 21 roles) replaced the "Nanny" and "Skilled Trades
    # & Maintenance" configurations with "Child Caregiver" and "Skilled
    # Trades", so scheduling NA/MW candidates failed in production with "No
    # active AI interview configuration found". The older names stay as
    # fallbacks for environments that still have them.
    INTERVIEW_ROLE_NAME_MAP = {
        NANNY: ('Child Caregiver', 'Nanny'),
        DRIVER: ('Driver',),
        HOUSEKEEPER: ('Housekeeper',),
        ELDERCOMPANION: ('Elderly Caregiver',),
        KITCHENASSISTANT: ('Restaurant Staff',),
        MAINTAINANCEWORKER: ('Skilled Trades', 'Skilled Trades & Maintenance'),
        NURSING_ASSISTANT: ('Nursing Assistant',),
        HOME_CARE_ASSISTANT: ('Home Care Assistant',),
        ELDERLY_MEDICAL_SUPPORT: ('Elderly Medical Support',),
        BASIC_PATIENT_SUPPORT: ('Basic Patient Support',),
        SPECIAL_NEEDS_CAREGIVER: ('Special Needs Caregiver',),
        HOTEL_HOUSEKEEPER: ('Hotel Housekeeper',),
        FRONT_DESK_AGENT: ('Front Desk Agent', 'Front Desk & Guest Service'),
        COMMERCIAL_CLEANER: ('Commercial Cleaner',),
        INDUSTRIAL_CLEANER: ('Industrial Cleaner',),
        SECURITY_GUARD: ('Security Guard',),
        EVENT_SECURITY: ('Event Security',),
        WAREHOUSE_STAFF: ('Warehouse Staff',),
        GENERAL_LABOR: ('General Labor',),
        FARM_WORKER: ('Farm Worker',),
        LIVESTOCK_SUPPORT: ('Livestock Support',),
        COOKING: ('Cooking (Household)',),
        OTHER: None,
    }


# Backwards-compatible name retained for existing API imports. New code should
# use CandidateJobRoles so the distinction from account-holder roles is clear.
candidateJobRoles = CandidateJobRoles


class Nationalities:
    US = "US"
    UK = "GB"
    CANADA = "CA"
    AUSTRALIA = "AU"
    GERMANY = "DE"
    FRANCE = "FR"
    SPAIN = "ES"
    ITALY = "IT"
    UAE = "AE"
    SAUDI = "SA"
    EGYPT = "EG"
    INDIA = "IN"
    CHINA = "CN"
    JAPAN = "JP"
    BRAZIL = "BR"
    MEXICO = "MX"
    OTHER = "OT"

    CHOICES = [
        (US, "United States"),
        (UK, "United Kingdom"),
        (CANADA, "Canada"),
        (AUSTRALIA, "Australia"),
        (GERMANY, "Germany"),
        (FRANCE, "France"),
        (SPAIN, "Spain"),
        (ITALY, "Italy"),
        (UAE, "UAE"),
        (SAUDI, "Saudi Arabia"),
        (EGYPT, "Egypt"),
        (INDIA, "India"),
        (CHINA, "China"),
        (JAPAN, "Japan"),
        (BRAZIL, "Brazil"),
        (MEXICO, "Mexico"),
        (OTHER, "Other"),
    ]


class Countries:
    """Full ISO 3166-1 alpha-2 list (code, English short name). Used by every
    new/updated country-of-residence and target-market dropdown across
    registration, candidate profiles, and settings. Nationalities above is a
    separate, shorter, already-in-production list for a different field
    (citizenship) - intentionally left untouched by this."""

    CHOICES = [
        ("AF", "Afghanistan"), ("AL", "Albania"), ("DZ", "Algeria"), ("AD", "Andorra"),
        ("AO", "Angola"), ("AG", "Antigua and Barbuda"), ("AR", "Argentina"), ("AM", "Armenia"),
        ("AU", "Australia"), ("AT", "Austria"), ("AZ", "Azerbaijan"), ("BS", "Bahamas"),
        ("BH", "Bahrain"), ("BD", "Bangladesh"), ("BB", "Barbados"), ("BY", "Belarus"),
        ("BE", "Belgium"), ("BZ", "Belize"), ("BJ", "Benin"), ("BT", "Bhutan"),
        ("BO", "Bolivia"), ("BA", "Bosnia and Herzegovina"), ("BW", "Botswana"), ("BR", "Brazil"),
        ("BN", "Brunei"), ("BG", "Bulgaria"), ("BF", "Burkina Faso"), ("BI", "Burundi"),
        ("CV", "Cabo Verde"), ("KH", "Cambodia"), ("CM", "Cameroon"), ("CA", "Canada"),
        ("CF", "Central African Republic"), ("TD", "Chad"), ("CL", "Chile"), ("CN", "China"),
        ("CO", "Colombia"), ("KM", "Comoros"), ("CG", "Congo"), ("CD", "Congo (DRC)"),
        ("CR", "Costa Rica"), ("CI", "Cote d'Ivoire"), ("HR", "Croatia"), ("CU", "Cuba"),
        ("CY", "Cyprus"), ("CZ", "Czechia"), ("DK", "Denmark"), ("DJ", "Djibouti"),
        ("DM", "Dominica"), ("DO", "Dominican Republic"), ("EC", "Ecuador"), ("EG", "Egypt"),
        ("SV", "El Salvador"), ("GQ", "Equatorial Guinea"), ("ER", "Eritrea"), ("EE", "Estonia"),
        ("SZ", "Eswatini"), ("ET", "Ethiopia"), ("FJ", "Fiji"), ("FI", "Finland"),
        ("FR", "France"), ("GA", "Gabon"), ("GM", "Gambia"), ("GE", "Georgia"),
        ("DE", "Germany"), ("GH", "Ghana"), ("GR", "Greece"), ("GD", "Grenada"),
        ("GT", "Guatemala"), ("GN", "Guinea"), ("GW", "Guinea-Bissau"), ("GY", "Guyana"),
        ("HT", "Haiti"), ("HN", "Honduras"), ("HU", "Hungary"), ("IS", "Iceland"),
        ("IN", "India"), ("ID", "Indonesia"), ("IR", "Iran"), ("IQ", "Iraq"),
        ("IE", "Ireland"), ("IL", "Israel"), ("IT", "Italy"), ("JM", "Jamaica"),
        ("JP", "Japan"), ("JO", "Jordan"), ("KZ", "Kazakhstan"), ("KE", "Kenya"),
        ("KI", "Kiribati"), ("KP", "Korea (North)"), ("KR", "Korea (South)"), ("KW", "Kuwait"),
        ("KG", "Kyrgyzstan"), ("LA", "Laos"), ("LV", "Latvia"), ("LB", "Lebanon"),
        ("LS", "Lesotho"), ("LR", "Liberia"), ("LY", "Libya"), ("LI", "Liechtenstein"),
        ("LT", "Lithuania"), ("LU", "Luxembourg"), ("MG", "Madagascar"), ("MW", "Malawi"),
        ("MY", "Malaysia"), ("MV", "Maldives"), ("ML", "Mali"), ("MT", "Malta"),
        ("MH", "Marshall Islands"), ("MR", "Mauritania"), ("MU", "Mauritius"), ("MX", "Mexico"),
        ("FM", "Micronesia"), ("MD", "Moldova"), ("MC", "Monaco"), ("MN", "Mongolia"),
        ("ME", "Montenegro"), ("MA", "Morocco"), ("MZ", "Mozambique"), ("MM", "Myanmar"),
        ("NA", "Namibia"), ("NR", "Nauru"), ("NP", "Nepal"), ("NL", "Netherlands"),
        ("NZ", "New Zealand"), ("NI", "Nicaragua"), ("NE", "Niger"), ("NG", "Nigeria"),
        ("MK", "North Macedonia"), ("NO", "Norway"), ("OM", "Oman"), ("PK", "Pakistan"),
        ("PW", "Palau"), ("PS", "Palestine"), ("PA", "Panama"), ("PG", "Papua New Guinea"),
        ("PY", "Paraguay"), ("PE", "Peru"), ("PH", "Philippines"), ("PL", "Poland"),
        ("PT", "Portugal"), ("QA", "Qatar"), ("RO", "Romania"), ("RU", "Russia"),
        ("RW", "Rwanda"), ("KN", "Saint Kitts and Nevis"), ("LC", "Saint Lucia"),
        ("VC", "Saint Vincent and the Grenadines"), ("WS", "Samoa"), ("SM", "San Marino"),
        ("ST", "Sao Tome and Principe"), ("SA", "Saudi Arabia"), ("SN", "Senegal"),
        ("RS", "Serbia"), ("SC", "Seychelles"), ("SL", "Sierra Leone"), ("SG", "Singapore"),
        ("SK", "Slovakia"), ("SI", "Slovenia"), ("SB", "Solomon Islands"), ("SO", "Somalia"),
        ("ZA", "South Africa"), ("SS", "South Sudan"), ("ES", "Spain"), ("LK", "Sri Lanka"),
        ("SD", "Sudan"), ("SR", "Suriname"), ("SE", "Sweden"), ("CH", "Switzerland"),
        ("SY", "Syria"), ("TW", "Taiwan"), ("TJ", "Tajikistan"), ("TZ", "Tanzania"),
        ("TH", "Thailand"), ("TL", "Timor-Leste"), ("TG", "Togo"), ("TO", "Tonga"),
        ("TT", "Trinidad and Tobago"), ("TN", "Tunisia"), ("TR", "Turkey"), ("TM", "Turkmenistan"),
        ("TV", "Tuvalu"), ("UG", "Uganda"), ("UA", "Ukraine"), ("AE", "United Arab Emirates"),
        ("GB", "United Kingdom"), ("US", "United States"), ("UY", "Uruguay"), ("UZ", "Uzbekistan"),
        ("VU", "Vanuatu"), ("VA", "Vatican City"), ("VE", "Venezuela"), ("VN", "Vietnam"),
        ("YE", "Yemen"), ("ZM", "Zambia"), ("ZW", "Zimbabwe"),
        # Not in the list: the user types the country (country_of_residence_other).
        ("OT", "Other"),
    ]


# Citizenship uses the same full country list (improvement deck: "all
# countries and nationalities, searchable"); the short 17-entry list it had
# before is a strict subset, so every stored value stays valid.
Nationalities.CHOICES = list(Countries.CHOICES)


class CompanySize:
    STARTUP = "1-10"
    SMALL = "11-50"
    MEDIUM = "51-200"
    LARGE = "201-1000"
    ENTERPRISE = "1000+"

    CHOICES = [
        (STARTUP, "1-10 employees"),
        (SMALL, "11-50 employees"),
        (MEDIUM, "51-200 employees"),
        (LARGE, "201-1000 employees"),
        (ENTERPRISE, "1000+ employees"),
    ]

class CandidateStatus:
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"
    HIRED = "HIRED"
    REJECTED = "REJECTED"
    
    CHOICES = [
        (ACTIVE, "Active"),
        (ARCHIVED, "Archived"),
        (HIRED, "Hired"),
        (REJECTED, "Rejected"),
    ]

class EvaluationType:
    INTERVIEW = "INTERVIEW"
    TECHNICAL_TEST = "TECHNICAL_TEST"
    ASSESSMENT = "ASSESSMENT"
    LANGUAGE_PROFICIENCY = "LANGUAGE_PROFICIENCY"
    
    CHOICES = [
        (INTERVIEW, "Interview"),
        (TECHNICAL_TEST, "Technical Test"),
        (ASSESSMENT, "Assessment"),
        (LANGUAGE_PROFICIENCY, "Language Proficiency"),
    ]


class EvaluationStatus:
    SCHEDULED = "SCHEDULED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    RESCHEDULED = "RESCHEDULED"
    
    CHOICES = [
        (SCHEDULED, "Scheduled"),
        (IN_PROGRESS, "In Progress"),
        (COMPLETED, "Completed"),
        (CANCELLED, "Cancelled"),
        (RESCHEDULED, "Rescheduled"),
    ]


class CertificateStatus:
    NOT_ISSUED = "NOT_ISSUED"
    PENDING = "PENDING"
    ISSUED = "ISSUED"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"
    # A candidate retaking the same role produces a new evaluation and its
    # own certificate; the older certificate for that candidate+role wasn't
    # invalidated for cause (that's REVOKED) - it was simply replaced by a
    # newer one. Knowledge Layer security spec v1.1 section 6.3 requires
    # this as a distinct status on the certificate lifecycle.
    SUPERSEDED = "SUPERSEDED"

    CHOICES = [
        (NOT_ISSUED, "Not Issued"),
        (PENDING, "Pending"),
        (ISSUED, "Issued"),
        (REVOKED, "Revoked"),
        (EXPIRED, "Expired"),
        (SUPERSEDED, "Superseded"),
    ]


class ScoreArea:
    
    COMMUNICATION = "COMMUNICATION"
    RELIABILITY = "RELIABILITY"
    PUNCTUALITY = "PUNCTUALITY"
    PROFESSIONALISM = "PROFESSIONALISM"
    TEAMWORK = "TEAMWORK"
    
    CLEANING = "CLEANING"
    MAINTENANCE = "MAINTENANCE"
    ORGANIZATION = "ORGANIZATION"
    ATTENTION_TO_DETAIL = "ATTENTION_TO_DETAIL"
    
    COMPANIONSHIP = "COMPANIONSHIP"
    PATIENCE = "PATIENCE"
    MEDICATION_MANAGEMENT = "MEDICATION_MANAGEMENT"
    FIRST_AID = "FIRST_AID"
    ELDERLY_CARE = "ELDERLY_CARE"
    CHILD_CARE = "CHILD_CARE"
    
    SAFE_DRIVING = "SAFE_DRIVING"
    ROUTE_PLANNING = "ROUTE_PLANNING"
    VEHICLE_MAINTENANCE = "VEHICLE_MAINTENANCE"
    NAVIGATION = "NAVIGATION"
    
    FOOD_PREPARATION = "FOOD_PREPARATION"
    KITCHEN_HYGIENE = "KITCHEN_HYGIENE"
    MENU_PLANNING = "MENU_PLANNING"
    BUDGETING = "BUDGETING"
    DIETARY_KNOWLEDGE = "DIETARY_KNOWLEDGE"
    
    CHOICES = [
        (COMMUNICATION, "Communication"),
        (RELIABILITY, "Reliability"),
        (PUNCTUALITY, "Punctuality"),
        (PROFESSIONALISM, "Professionalism"),
        (TEAMWORK, "Teamwork"),
        
        (CLEANING, "Cleaning"),
        (MAINTENANCE, "Maintenance"),
        (ORGANIZATION, "Organization"),
        (ATTENTION_TO_DETAIL, "Attention to Detail"),
        
        (COMPANIONSHIP, "Companionship"),
        (PATIENCE, "Patience"),
        (MEDICATION_MANAGEMENT, "Medication Management"),
        (FIRST_AID, "First Aid"),
        (ELDERLY_CARE, "Elderly Care"),
        (CHILD_CARE, "Child Care"),
        
        (SAFE_DRIVING, "Safe Driving"),
        (ROUTE_PLANNING, "Route Planning"),
        (VEHICLE_MAINTENANCE, "Vehicle Maintenance"),
        (NAVIGATION, "Navigation"),
        
        (FOOD_PREPARATION, "Food Preparation"),
        (KITCHEN_HYGIENE, "Kitchen Hygiene"),
        (MENU_PLANNING, "Menu Planning"),
        (BUDGETING, "Budgeting"),
        (DIETARY_KNOWLEDGE, "Dietary Knowledge"),
        
    ]


JOB_ROLE_SCORE_AREAS = {
    "HK": [
        ScoreArea.CLEANING,
        ScoreArea.MAINTENANCE,
        ScoreArea.ORGANIZATION,
        ScoreArea.ATTENTION_TO_DETAIL,
        ScoreArea.RELIABILITY,
        ScoreArea.PUNCTUALITY,
        ScoreArea.COMMUNICATION,
    ],
    
    "EC": [
        ScoreArea.COMPANIONSHIP,
        ScoreArea.PATIENCE,
        ScoreArea.MEDICATION_MANAGEMENT,
        ScoreArea.FIRST_AID,
        ScoreArea.ELDERLY_CARE,
        ScoreArea.COMMUNICATION,
        ScoreArea.RELIABILITY,
    ],
    "NA": [
        ScoreArea.FIRST_AID,
        ScoreArea.MEDICATION_MANAGEMENT,
        ScoreArea.ELDERLY_CARE,
        ScoreArea.PATIENCE,
        ScoreArea.COMMUNICATION,
        ScoreArea.PROFESSIONALISM,
        ScoreArea.TEAMWORK,
    ],
    
    "DR": [
        ScoreArea.SAFE_DRIVING,
        ScoreArea.ROUTE_PLANNING,
        ScoreArea.VEHICLE_MAINTENANCE,
        ScoreArea.NAVIGATION,
        ScoreArea.PUNCTUALITY,
        ScoreArea.RELIABILITY,
        ScoreArea.PROFESSIONALISM,
    ],
    
    "KA": [
        ScoreArea.FOOD_PREPARATION,
        ScoreArea.KITCHEN_HYGIENE,
        ScoreArea.MENU_PLANNING,
        ScoreArea.CLEANING,
        ScoreArea.BUDGETING,
        ScoreArea.DIETARY_KNOWLEDGE,
        ScoreArea.ORGANIZATION,
        ScoreArea.TEAMWORK,
    ],
    
    "MW": [
        ScoreArea.MAINTENANCE,
        ScoreArea.ORGANIZATION,
        ScoreArea.ATTENTION_TO_DETAIL,
        ScoreArea.RELIABILITY,
        ScoreArea.PUNCTUALITY,
        ScoreArea.COMMUNICATION,
    ],
    
    "OT": [
        ScoreArea.COMMUNICATION,
        ScoreArea.RELIABILITY,
        ScoreArea.PUNCTUALITY,
        ScoreArea.PROFESSIONALISM,
        ScoreArea.TEAMWORK,
    ],
}

class PaymentMethodConstants:
    CARD = "CARD"
    BANK_TRANSFER = "BANK_TRANSFER"
    
    CHOICES = [
        (CARD, "Credit/Debit Card"),
        (BANK_TRANSFER, "Bank Transfer"),
    ]

class PaymentStatus:
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"
    CANCELLED = "CANCELLED"
    
    CHOICES = [
        (PENDING, "Pending"),
        (SUCCEEDED, "Succeeded"),
        (FAILED, "Failed"),
        (REFUNDED, "Refunded"),
        (CANCELLED, "Cancelled"),
    ]

class SubscriptionStatus:
    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    CANCELED = "CANCELED"
    INCOMPLETE = "INCOMPLETE"
    INCOMPLETE_EXPIRED = "INCOMPLETE_EXPIRED"
    TRIALING = "TRIALING"
    UNPAID = "UNPAID"
    
    CHOICES = [
        (ACTIVE, "Active"),
        (PAST_DUE, "Past Due"),
        (CANCELED, "Canceled"),
        (INCOMPLETE, "Incomplete"),
        (INCOMPLETE_EXPIRED, "Incomplete Expired"),
        (TRIALING, "Trialing"),
        (UNPAID, "Unpaid"),
    ]


class BillingInterval:
    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    YEARLY = "YEARLY"
    
    CHOICES = [
        (MONTHLY, "Monthly"),
        (QUARTERLY, "Quarterly"),
        (YEARLY, "Yearly"),
    ]


class InvoiceStatus:
    DRAFT = "DRAFT"
    OPEN = "OPEN"
    PAID = "PAID"
    VOID = "VOID"
    UNCOLLECTIBLE = "UNCOLLECTIBLE"
    
    CHOICES = [
        (DRAFT, "Draft"),
        (OPEN, "Open"),
        (PAID, "Paid"),
        (VOID, "Void"),
        (UNCOLLECTIBLE, "Uncollectible"),
    ]
    

class AuditLogCategory:
    USER = "USER"
    CANDIDATE = "CANDIDATE"
    SESSION = "SESSION"
    QUESTION = "QUESTION"
    VOICE = "VOICE"
    AI_PROCESSING = "AI_PROCESSING"
    INTEGRITY = "INTEGRITY"
    EVALUATION = "EVALUATION"
    SUBSCRIPTION = "SUBSCRIPTION"
    PAYMENT = "PAYMENT"
    DOCUMENT = "DOCUMENT"
    SECURITY = "SECURITY"
    COMPANY = "COMPANY"
    TEAM = "TEAM"
    BILLING = "BILLING"
    SYSTEM = "SYSTEM"
    KNOWLEDGE_BASE = "KNOWLEDGE_BASE"

    CHOICES = [
        (USER, "User Management"),
        (CANDIDATE, "Candidate Management"),
        (SESSION, "Interview Session"),
        (QUESTION, "Interview Question"),
        (VOICE, "Voice Pipeline"),
        (AI_PROCESSING, "AI Processing"),
        (INTEGRITY, "Integrity Monitoring"),
        (EVALUATION, "Evaluation"),
        (SUBSCRIPTION, "Subscription"),
        (PAYMENT, "Payment"),
        (DOCUMENT, "Document"),
        (SECURITY, "Security"),
        (COMPANY, "Company"),
        (TEAM, "Team"),
        (BILLING, "Billing"),
        (KNOWLEDGE_BASE, "Knowledge Base"),
        (SYSTEM, "System"),
    ]


class AuditLogAction:
    USER_CREATED = "USER_CREATED"
    USER_UPDATED = "USER_UPDATED"
    USER_DELETED = "USER_DELETED"
    USER_VERIFIED = "USER_VERIFIED"
    PASSWORD_CHANGE = "PASSWORD_CHANGE"
    PASSWORD_RESET = "PASSWORD_RESET"
    
    CANDIDATE_CREATED = "CANDIDATE_CREATED"
    CANDIDATE_UPDATED = "CANDIDATE_UPDATED"
    CANDIDATE_DELETED = "CANDIDATE_DELETED"
    CANDIDATE_SHARED = "CANDIDATE_SHARED"
    
    VIEW_MY_CANDIDATES = "VIEW_MY_CANDIDATES"
    VIEW_SHARED_CANDIDATES = "VIEW_SHARED_CANDIDATES"
    VIEW_CANDIDATE = "VIEW_CANDIDATE"
    VIEW_CANDIDATES_LIST = "VIEW_CANDIDATES_LIST"

    SESSION_CREATED = "SESSION_CREATED"
    SESSION_VERIFICATION_PENDING = "SESSION_VERIFICATION_PENDING"
    SESSION_READY = "SESSION_READY"
    SESSION_STARTED = "SESSION_STARTED"
    SESSION_PAUSED = "SESSION_PAUSED"
    SESSION_RESUMED = "SESSION_RESUMED"
    SESSION_COMPLETED = "SESSION_COMPLETED"
    SESSION_FAILED = "SESSION_FAILED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    SESSION_CANCELLED = "SESSION_CANCELLED"
    QUESTION_SENT = "QUESTION_SENT"
    QUESTION_VIEWED = "QUESTION_VIEWED"
    ANSWER_SUBMITTED = "ANSWER_SUBMITTED"
    AUDIO_UPLOAD_STARTED = "AUDIO_UPLOAD_STARTED"
    AUDIO_UPLOAD_COMPLETED = "AUDIO_UPLOAD_COMPLETED"
    QUESTION_AUDIO_GENERATED = "QUESTION_AUDIO_GENERATED"
    TRANSCRIPTION_REQUESTED = "TRANSCRIPTION_REQUESTED"
    TRANSCRIPTION_COMPLETED = "TRANSCRIPTION_COMPLETED"
    TRANSCRIPTION_FAILED = "TRANSCRIPTION_FAILED"
    TRANSLATION_REQUESTED = "TRANSLATION_REQUESTED"
    TRANSLATION_COMPLETED = "TRANSLATION_COMPLETED"
    TRANSLATION_FAILED = "TRANSLATION_FAILED"
    INTERPRETATION_REQUESTED = "INTERPRETATION_REQUESTED"
    INTERPRETATION_COMPLETED = "INTERPRETATION_COMPLETED"
    INTERPRETATION_FAILED = "INTERPRETATION_FAILED"
    RULE_INPUT_PREPARATION_STARTED = "RULE_INPUT_PREPARATION_STARTED"
    RULE_INPUT_PREPARATION_COMPLETED = "RULE_INPUT_PREPARATION_COMPLETED"
    RULE_INPUT_PREPARATION_FAILED = "RULE_INPUT_PREPARATION_FAILED"
    AI_PROCESSING_QUEUED = "AI_PROCESSING_QUEUED"
    AI_PROCESSING_STARTED = "AI_PROCESSING_STARTED"
    AI_PROCESSING_REQUIRES_HUMAN_REVIEW = "AI_PROCESSING_REQUIRES_HUMAN_REVIEW"
    AI_PROCESSING_COMPLETED = "AI_PROCESSING_COMPLETED"
    RESPONSE_ATTACHED = "RESPONSE_ATTACHED"
    SESSION_MOVED_TO_NEXT_QUESTION = "SESSION_MOVED_TO_NEXT_QUESTION"

    
    EVALUATION_CREATED = "EVALUATION_CREATED"
    EVALUATION_UPDATED = "EVALUATION_UPDATED"
    EVALUATION_COMPLETED = "EVALUATION_COMPLETED"
    EVALUATION_CANCELLED = "EVALUATION_CANCELLED"
    EVALUATION_RESCHEDULED = "EVALUATION_RESCHEDULED"
    EVALUATION_DELETED = "EVALUATION_DELETED"
    EVALUATOR_RATING_SUBMITTED = "EVALUATOR_RATING_SUBMITTED"
    RULE_ENGINE_DECISION_RECORDED = "RULE_ENGINE_DECISION_RECORDED"
    REPORT_GENERATION_STARTED = "REPORT_GENERATION_STARTED"
    REPORT_GENERATION_COMPLETED = "REPORT_GENERATION_COMPLETED"
    REPORT_GENERATION_FAILED = "REPORT_GENERATION_FAILED"
    REPORT_VIEWED = "REPORT_VIEWED"
    REPORT_REGENERATED = "REPORT_REGENERATED"
    PREVIOUS_REPORT_MARKED_STALE = "PREVIOUS_REPORT_MARKED_STALE"
    REPORT_EXPORT_PAYLOAD_REQUESTED = "REPORT_EXPORT_PAYLOAD_REQUESTED"
    REPORT_ACCESS_DENIED = "REPORT_ACCESS_DENIED"
    CERTIFICATE_ISSUED = "CERTIFICATE_ISSUED"
    CERTIFICATE_REVOKED = "CERTIFICATE_REVOKED"
    CERTIFICATE_SUPERSEDED = "CERTIFICATE_SUPERSEDED"
    EVALUATION_READINESS_CORRECTED = "EVALUATION_READINESS_CORRECTED"

    KNOWLEDGE_ENTRY_CREATED = "KNOWLEDGE_ENTRY_CREATED"
    KNOWLEDGE_ENTRY_UPDATED = "KNOWLEDGE_ENTRY_UPDATED"
    KNOWLEDGE_ENTRY_ARCHIVED = "KNOWLEDGE_ENTRY_ARCHIVED"
    TASK_OBSERVATION_STARTED = "TASK_OBSERVATION_STARTED"
    TASK_OBSERVATION_COMPLETED = "TASK_OBSERVATION_COMPLETED"
    TASK_OBSERVATION_FAILED = "TASK_OBSERVATION_FAILED"
    TASK_RESULT_VIEWED = "TASK_RESULT_VIEWED"
    TASK_OBSERVATION_REQUIRES_REVIEW = "TASK_OBSERVATION_REQUIRES_REVIEW"
    TASK_OBSERVATION_INVALID_TRANSITION = "TASK_OBSERVATION_INVALID_TRANSITION"
    VIEW_EVALUATION = "VIEW_EVALUATION"
    VIEW_EVALUATIONS_LIST = "VIEW_EVALUATIONS_LIST"
    VIEW_UPCOMING_EVALUATIONS = "VIEW_UPCOMING_EVALUATIONS"
    VIEW_PAST_EVALUATIONS = "VIEW_PAST_EVALUATIONS"
    VIEW_MY_EVALUATIONS = "VIEW_MY_EVALUATIONS"
    VIEW_CANDIDATE_EVALUATIONS = "VIEW_CANDIDATE_EVALUATIONS"
    
    SCORE_CATEGORY_CREATED = "SCORE_CATEGORY_CREATED"
    SCORE_CATEGORY_UPDATED = "SCORE_CATEGORY_UPDATED"
    SCORE_CATEGORY_DELETED = "SCORE_CATEGORY_DELETED"

    SCORE_SET_CREATED = "SCORE_SET_CREATED"
    SCORE_SET_UPDATED = "SCORE_SET_UPDATED"
    SCORE_SET_DELETED = "SCORE_SET_DELETED"
    SCORE_SET_RECALCULATED = "SCORE_SET_RECALCULATED"
    VIEW_SCORE_SET = "VIEW_SCORE_SET"
    VIEW_SCORE_SETS_LIST = "VIEW_SCORE_SETS_LIST"
    VIEW_SCORES_IN_SET = "VIEW_SCORES_IN_SET"

    INDIVIDUAL_SCORE_CREATED = "INDIVIDUAL_SCORE_CREATED"
    INDIVIDUAL_SCORE_UPDATED = "INDIVIDUAL_SCORE_UPDATED"
    INDIVIDUAL_SCORE_DELETED = "INDIVIDUAL_SCORE_DELETED"
    VIEW_INDIVIDUAL_SCORE = "VIEW_INDIVIDUAL_SCORE"
    VIEW_INDIVIDUAL_SCORES_LIST = "VIEW_INDIVIDUAL_SCORES_LIST"

    VIEW_JOB_ROLE_AREAS = "VIEW_JOB_ROLE_AREAS"
    VIEW_JOB_ROLE_AREAS_BY_ROLE = "VIEW_JOB_ROLE_AREAS_BY_ROLE"
    
    DOCUMENT_UPLOADED = "DOCUMENT_UPLOADED"
    DOCUMENT_VERIFIED = "DOCUMENT_VERIFIED"
    DOCUMENT_REJECTED = "DOCUMENT_REJECTED"
    DOCUMENT_CONTACT_REQUESTED = "DOCUMENT_CONTACT_REQUESTED"
    
    SUBSCRIPTION_CREATED = "SUBSCRIPTION_CREATED"
    SUBSCRIPTION_UPDATED = "SUBSCRIPTION_UPDATED"
    SUBSCRIPTION_CANCELLED = "SUBSCRIPTION_CANCELLED"
    SUBSCRIPTION_REACTIVATED = "SUBSCRIPTION_REACTIVATED"

    PACKAGE_REQUEST_SUBMITTED = "PACKAGE_REQUEST_SUBMITTED"
    PACKAGE_REQUEST_APPROVED = "PACKAGE_REQUEST_APPROVED"
    PACKAGE_REQUEST_PAID = "PACKAGE_REQUEST_PAID"
    PACKAGE_REQUEST_DENIED = "PACKAGE_REQUEST_DENIED"
    PACKAGE_REQUEST_BANK_TRANSFER_CONFIRMED = "PACKAGE_REQUEST_BANK_TRANSFER_CONFIRMED"

    PAYMENT_SUCCEEDED = "PAYMENT_SUCCEEDED"
    PAYMENT_FAILED = "PAYMENT_FAILED"
    PAYMENT_REFUNDED = "PAYMENT_REFUNDED"
    RESERVATION_ANOMALY_DETECTED = "RESERVATION_ANOMALY_DETECTED"
    VIEW_PRICES_LIST = "VIEW_PRICES_LIST"
    VIEW_PRICES_FOR_USER = "VIEW_PRICES_FOR_USER"
    SYNC_PRICES_FROM_STRIPE = "SYNC_PRICES_FROM_STRIPE"

    CUSTOMER_RETRIEVED = "CUSTOMER_RETRIEVED"

    VIEW_PAYMENT_METHODS = "VIEW_PAYMENT_METHODS"
    CREATE_SETUP_INTENT = "CREATE_SETUP_INTENT"
    ATTACH_PAYMENT_METHOD = "ATTACH_PAYMENT_METHOD"
    DETACH_PAYMENT_METHOD = "DETACH_PAYMENT_METHOD"
    SET_DEFAULT_PAYMENT_METHOD = "SET_DEFAULT_PAYMENT_METHOD"

    VIEW_SUBSCRIPTIONS_LIST = "VIEW_SUBSCRIPTIONS_LIST"
    VIEW_SUBSCRIPTION_DETAILS = "VIEW_SUBSCRIPTION_DETAILS"
    SUBSCRIPTION_CREATION_FAILED = "SUBSCRIPTION_CREATION_FAILED"
    SUBSCRIPTION_PLAN_CHANGED = "SUBSCRIPTION_PLAN_CHANGED"
    SUBSCRIPTION_QUANTITY_UPDATED = "SUBSCRIPTION_QUANTITY_UPDATED"
    SUBSCRIPTION_REACTIVATED = "SUBSCRIPTION_REACTIVATED"
    VIEW_UPCOMING_INVOICE = "VIEW_UPCOMING_INVOICE"
    VIEW_SUBSCRIPTION_USAGE = "VIEW_SUBSCRIPTION_USAGE"
    VIEW_ACTIVE_SUBSCRIPTIONS = "VIEW_ACTIVE_SUBSCRIPTIONS"
    VIEW_SUBSCRIPTION_INVOICES = "VIEW_SUBSCRIPTION_INVOICES"

    ADMIN_VIEW_ALL_SUBSCRIPTIONS = "ADMIN_VIEW_ALL_SUBSCRIPTIONS"
    ADMIN_VIEW_SUBSCRIPTION_DETAILS = "ADMIN_VIEW_SUBSCRIPTION_DETAILS"
    ADMIN_VIEW_SUBSCRIPTION_STATS = "ADMIN_VIEW_SUBSCRIPTION_STATS"

    VIEW_PAYMENTS_LIST = "VIEW_PAYMENTS_LIST"
    VIEW_PAYMENT_DETAILS = "VIEW_PAYMENT_DETAILS"
    CREATE_PAYMENT_INTENT = "CREATE_PAYMENT_INTENT"

    VIEW_INVOICES_LIST = "VIEW_INVOICES_LIST"
    VIEW_INVOICE_DETAILS = "VIEW_INVOICE_DETAILS"

    STRIPE_WEBHOOK_RECEIVED = "STRIPE_WEBHOOK_RECEIVED"
    STRIPE_WEBHOOK_ERROR = "STRIPE_WEBHOOK_ERROR"

    DEBUG_SUBSCRIPTION_DATA = "DEBUG_SUBSCRIPTION_DATA"
    DEBUG_PAYMENT_DATA = "DEBUG_PAYMENT_DATA"
    RETRY_SUBSCRIPTION_PAYMENT = "RETRY_SUBSCRIPTION_PAYMENT"
    SYNC_SUBSCRIPTION_STATUS = "SYNC_SUBSCRIPTION_STATUS"
    CHECK_ALL_SUBSCRIPTIONS = "CHECK_ALL_SUBSCRIPTIONS"
    SYNC_ALL_SUBSCRIPTIONS = "SYNC_ALL_SUBSCRIPTIONS"
    
    TWO_FACTOR_ENABLED = "TWO_FACTOR_ENABLED"
    TWO_FACTOR_DISABLED = "TWO_FACTOR_DISABLED"
    LOGIN_SUCCESS = "LOGIN_SUCCESS"
    LOGIN_FAILED = "LOGIN_FAILED"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    
    COMPANY_CREATED = "COMPANY_CREATED"
    COMPANY_UPDATED = "COMPANY_UPDATED"
    COMPANY_VERIFIED = "COMPANY_VERIFIED"
    
    TEAM_MEMBER_INVITED = "TEAM_MEMBER_INVITED"
    TEAM_MEMBER_JOINED = "TEAM_MEMBER_JOINED"
    TEAM_MEMBER_REMOVED = "TEAM_MEMBER_REMOVED"
    TEAM_MEMBER_UPDATED = "TEAM_MEMBER_UPDATED"
    
    INVOICE_GENERATED = "INVOICE_GENERATED"
    PAYMENT_METHOD_ADDED = "PAYMENT_METHOD_ADDED"
    PAYMENT_METHOD_REMOVED = "PAYMENT_METHOD_REMOVED"
    
    SYSTEM_CONFIG_CHANGED = "SYSTEM_CONFIG_CHANGED"
    SERVICE_INCIDENT_OPENED = "SERVICE_INCIDENT_OPENED"
    SERVICE_INCIDENT_UPDATED = "SERVICE_INCIDENT_UPDATED"
    API_KEY_CREATED = "API_KEY_CREATED"
    API_KEY_REVOKED = "API_KEY_REVOKED"

    AGREEMENT_ACCEPTED = "AGREEMENT_ACCEPTED"
    AGREEMENT_SIGN_INITIATED = "AGREEMENT_SIGN_INITIATED"
    AGREEMENT_SIGNED = "AGREEMENT_SIGNED"
    AGREEMENT_SIGN_FAILED = "AGREEMENT_SIGN_FAILED"
    AGREEMENT_VERSION_UPDATED = "AGREEMENT_VERSION_UPDATED"
    COMPANY_STAMP_UPLOADED = "COMPANY_STAMP_UPLOADED"

    INFLUENCER_SAVED = "INFLUENCER_SAVED"
    REFERRAL_ATTACHED = "REFERRAL_ATTACHED"
    REFERRAL_COMMISSION_CANCELLED = "REFERRAL_COMMISSION_CANCELLED"
    REFERRAL_PAYOUT_RECORDED = "REFERRAL_PAYOUT_RECORDED"
    INFLUENCER_INVITED = "INFLUENCER_INVITED"
    INFLUENCER_DETAILS_SUBMITTED = "INFLUENCER_DETAILS_SUBMITTED"
    INFLUENCER_DETAILS_REVIEWED = "INFLUENCER_DETAILS_REVIEWED"
    INFLUENCER_DATA_VIEWED = "INFLUENCER_DATA_VIEWED"
    INFLUENCER_AGREEMENT_ISSUED = "INFLUENCER_AGREEMENT_ISSUED"
    INFLUENCER_AGREEMENT_SIGNED = "INFLUENCER_AGREEMENT_SIGNED"
    INFLUENCER_ACTIVATED = "INFLUENCER_ACTIVATED"

    CHOICES = [
        (USER_CREATED, "User Created"),
        (USER_UPDATED, "User Updated"),
        (USER_DELETED, "User Deleted"),
        (USER_VERIFIED, "User Verified"),
        (PASSWORD_CHANGE, "Password Changed"),
        (PASSWORD_RESET, "Password Reset"),
        
        (CANDIDATE_CREATED, "Candidate Created"),
        (CANDIDATE_UPDATED, "Candidate Updated"),
        (CANDIDATE_DELETED, "Candidate Deleted"),
        (CANDIDATE_SHARED, "Candidate Shared"),
        
        (VIEW_MY_CANDIDATES, "Viewed My Candidates"),
        (VIEW_SHARED_CANDIDATES, "Viewed Shared Candidates"),
        (VIEW_CANDIDATE, "Viewed Candidate Details"),
        (VIEW_CANDIDATES_LIST, "Viewed Candidates List"),

        (SESSION_CREATED, "Session Created"),
        (SESSION_VERIFICATION_PENDING, "Session Verification Pending"),
        (SESSION_READY, "Session Ready"),
        (SESSION_STARTED, "Session Started"),
        (SESSION_PAUSED, "Session Paused"),
        (SESSION_RESUMED, "Session Resumed"),
        (SESSION_COMPLETED, "Session Completed"),
        (SESSION_FAILED, "Session Failed"),
        (SESSION_EXPIRED, "Session Expired"),
        (SESSION_CANCELLED, "Session Cancelled"),
        (QUESTION_SENT, "Question Sent"),
        (QUESTION_VIEWED, "Question Viewed"),
        (ANSWER_SUBMITTED, "Answer Submitted"),
        (AUDIO_UPLOAD_STARTED, "Audio Upload Started"),
        (AUDIO_UPLOAD_COMPLETED, "Audio Upload Completed"),
        (QUESTION_AUDIO_GENERATED, "Question Audio Generated"),
        (TRANSCRIPTION_REQUESTED, "Transcription Requested"),
        (TRANSCRIPTION_COMPLETED, "Transcription Completed"),
        (TRANSCRIPTION_FAILED, "Transcription Failed"),
        (TRANSLATION_REQUESTED, "Translation Requested"),
        (TRANSLATION_COMPLETED, "Translation Completed"),
        (TRANSLATION_FAILED, "Translation Failed"),
        (INTERPRETATION_REQUESTED, "Interpretation Requested"),
        (INTERPRETATION_COMPLETED, "Interpretation Completed"),
        (INTERPRETATION_FAILED, "Interpretation Failed"),
        (RULE_INPUT_PREPARATION_STARTED, "Rule Input Preparation Started"),
        (RULE_INPUT_PREPARATION_COMPLETED, "Rule Input Preparation Completed"),
        (RULE_INPUT_PREPARATION_FAILED, "Rule Input Preparation Failed"),
        (AI_PROCESSING_QUEUED, "AI Processing Queued"),
        (AI_PROCESSING_STARTED, "AI Processing Started"),
        (AI_PROCESSING_REQUIRES_HUMAN_REVIEW, "AI Processing Requires Human Review"),
        (AI_PROCESSING_COMPLETED, "AI Processing Completed"),
        (RESPONSE_ATTACHED, "Response Attached"),
        (SESSION_MOVED_TO_NEXT_QUESTION, "Session Moved To Next Question"),
        
        (EVALUATION_CREATED, "Evaluation Created"),
        (EVALUATION_UPDATED, "Evaluation Updated"),
        (EVALUATION_COMPLETED, "Evaluation Completed"),
        (EVALUATION_CANCELLED, "Evaluation Cancelled"),
        (EVALUATION_RESCHEDULED, "Evaluation Rescheduled"),
        (EVALUATION_DELETED, "Evaluation Deleted"),
        (EVALUATOR_RATING_SUBMITTED, "Evaluator Rating Submitted"),
        (RULE_ENGINE_DECISION_RECORDED, "Rule Engine Decision Recorded"),
        (REPORT_GENERATION_STARTED, "Report Generation Started"),
        (REPORT_GENERATION_COMPLETED, "Report Generation Completed"),
        (REPORT_GENERATION_FAILED, "Report Generation Failed"),
        (REPORT_VIEWED, "Report Viewed"),
        (REPORT_REGENERATED, "Report Regenerated"),
        (PREVIOUS_REPORT_MARKED_STALE, "Previous Report Marked Stale"),
        (REPORT_EXPORT_PAYLOAD_REQUESTED, "Report Export Payload Requested"),
        (REPORT_ACCESS_DENIED, "Report Access Denied"),
        (CERTIFICATE_ISSUED, "Certificate Issued"),
        (CERTIFICATE_REVOKED, "Certificate Revoked"),
        (CERTIFICATE_SUPERSEDED, "Certificate Superseded"),
        (EVALUATION_READINESS_CORRECTED, "Evaluation Readiness Corrected"),
        (KNOWLEDGE_ENTRY_CREATED, "Knowledge Entry Created"),
        (KNOWLEDGE_ENTRY_UPDATED, "Knowledge Entry Updated"),
        (KNOWLEDGE_ENTRY_ARCHIVED, "Knowledge Entry Archived"),
        (TASK_OBSERVATION_STARTED, "Task Observation Started"),
        (TASK_OBSERVATION_COMPLETED, "Task Observation Completed"),
        (TASK_OBSERVATION_FAILED, "Task Observation Failed"),
        (TASK_RESULT_VIEWED, "Task Result Viewed"),
        (TASK_OBSERVATION_REQUIRES_REVIEW, "Task Observation Requires Review"),
        (TASK_OBSERVATION_INVALID_TRANSITION, "Task Observation Invalid Transition"),
        (VIEW_EVALUATION, "Viewed Evaluation Details"),
        (VIEW_EVALUATIONS_LIST, "Viewed Evaluations List"),
        (VIEW_UPCOMING_EVALUATIONS, "Viewed Upcoming Evaluations"),
        (VIEW_PAST_EVALUATIONS, "Viewed Past Evaluations"),
        (VIEW_MY_EVALUATIONS, "Viewed My Evaluations"),
        (VIEW_CANDIDATE_EVALUATIONS, "Viewed Candidate Evaluations"),
        
        (SCORE_CATEGORY_CREATED, "Score Category Created"),
        (SCORE_CATEGORY_UPDATED, "Score Category Updated"),
        (SCORE_CATEGORY_DELETED, "Score Category Deleted"),
        (SCORE_SET_CREATED, "Score Set Created"),
        (SCORE_SET_UPDATED, "Score Set Updated"),
        (SCORE_SET_DELETED, "Score Set Deleted"),
        (SCORE_SET_RECALCULATED, "Score Set Recalculated"),
        (VIEW_SCORE_SET, "Viewed Score Set"),
        (VIEW_SCORE_SETS_LIST, "Viewed Score Sets List"),
        (VIEW_SCORES_IN_SET, "Viewed Scores in Set"),
        (INDIVIDUAL_SCORE_CREATED, "Individual Score Created"),
        (INDIVIDUAL_SCORE_UPDATED, "Individual Score Updated"),
        (INDIVIDUAL_SCORE_DELETED, "Individual Score Deleted"),
        (VIEW_INDIVIDUAL_SCORE, "Viewed Individual Score"),
        (VIEW_INDIVIDUAL_SCORES_LIST, "Viewed Individual Scores List"),
        (VIEW_JOB_ROLE_AREAS, "Viewed Job Role Areas"),
        (VIEW_JOB_ROLE_AREAS_BY_ROLE, "Viewed Job Role Areas By Role"),
        
        (DOCUMENT_UPLOADED, "Document Uploaded"),
        (DOCUMENT_VERIFIED, "Document Verified"),
        (DOCUMENT_REJECTED, "Document Rejected"),
        (DOCUMENT_CONTACT_REQUESTED, "Admin Contacted Applicant About Documents"),
        
        (SUBSCRIPTION_CREATED, "Subscription Created"),
        (SUBSCRIPTION_UPDATED, "Subscription Updated"),
        (SUBSCRIPTION_CANCELLED, "Subscription Cancelled"),
        (SUBSCRIPTION_REACTIVATED, "Subscription Reactivated"),

        (PACKAGE_REQUEST_SUBMITTED, "Package Request Submitted"),
        (PACKAGE_REQUEST_APPROVED, "Package Request Approved"),
        (PACKAGE_REQUEST_PAID, "Package Request Paid"),
        (PACKAGE_REQUEST_DENIED, "Package Request Denied"),
        (PACKAGE_REQUEST_BANK_TRANSFER_CONFIRMED, "Package Request Bank Transfer Confirmed"),

        (PAYMENT_SUCCEEDED, "Payment Succeeded"),
        (PAYMENT_FAILED, "Payment Failed"),
        (PAYMENT_REFUNDED, "Payment Refunded"),
        (RESERVATION_ANOMALY_DETECTED, "Reservation Anomaly Detected"),
        (VIEW_PRICES_LIST, "Viewed Prices List"),
        (VIEW_PRICES_FOR_USER, "Viewed Filtered Prices"),
        (SYNC_PRICES_FROM_STRIPE, "Synced Prices from Stripe"),
        (CUSTOMER_RETRIEVED, "Customer Retrieved/Created"),
        (VIEW_PAYMENT_METHODS, "Viewed Payment Methods"),
        (CREATE_SETUP_INTENT, "Created Setup Intent"),
        (ATTACH_PAYMENT_METHOD, "Attached Payment Method"),
        (DETACH_PAYMENT_METHOD, "Detached Payment Method"),
        (SET_DEFAULT_PAYMENT_METHOD, "Set Default Payment Method"),
        (VIEW_SUBSCRIPTIONS_LIST, "Viewed Subscriptions List"),
        (VIEW_SUBSCRIPTION_DETAILS, "Viewed Subscription Details"),
        (SUBSCRIPTION_CREATION_FAILED, "Subscription Creation Failed"),
        (SUBSCRIPTION_PLAN_CHANGED, "Subscription Plan Changed"),
        (SUBSCRIPTION_QUANTITY_UPDATED, "Subscription Quantity Updated"),
        (SUBSCRIPTION_REACTIVATED, "Subscription Reactivated"),
        (VIEW_UPCOMING_INVOICE, "Viewed Upcoming Invoice"),
        (VIEW_SUBSCRIPTION_USAGE, "Viewed Subscription Usage"),
        (VIEW_ACTIVE_SUBSCRIPTIONS, "Viewed Active Subscriptions"),
        (VIEW_SUBSCRIPTION_INVOICES, "Viewed Subscription Invoices"),
        (ADMIN_VIEW_ALL_SUBSCRIPTIONS, "Admin Viewed All Subscriptions"),
        (ADMIN_VIEW_SUBSCRIPTION_DETAILS, "Admin Viewed Subscription Details"),
        (ADMIN_VIEW_SUBSCRIPTION_STATS, "Admin Viewed Subscription Stats"),
        (VIEW_PAYMENTS_LIST, "Viewed Payments List"),
        (VIEW_PAYMENT_DETAILS, "Viewed Payment Details"),
        (CREATE_PAYMENT_INTENT, "Created Payment Intent"),
        (VIEW_INVOICES_LIST, "Viewed Invoices List"),
        (VIEW_INVOICE_DETAILS, "Viewed Invoice Details"),
        (STRIPE_WEBHOOK_RECEIVED, "Stripe Webhook Received"),
        (STRIPE_WEBHOOK_ERROR, "Stripe Webhook Error"),
        (DEBUG_SUBSCRIPTION_DATA, "Debug Subscription Data"),
        (DEBUG_PAYMENT_DATA, "Debug Payment Data"),
        (RETRY_SUBSCRIPTION_PAYMENT, "Retried Subscription Payment"),
        (SYNC_SUBSCRIPTION_STATUS, "Synced Subscription Status"),
        (CHECK_ALL_SUBSCRIPTIONS, "Checked All Subscriptions"),
        (SYNC_ALL_SUBSCRIPTIONS, "Synced All Subscriptions"),
        
        
        (TWO_FACTOR_ENABLED, "2FA Enabled"),
        (TWO_FACTOR_DISABLED, "2FA Disabled"),
        (LOGIN_SUCCESS, "Signed In"),
        (LOGIN_FAILED, "Login Failed"),
        (ACCOUNT_LOCKED, "Account Locked"),
        
        (COMPANY_CREATED, "Company Created"),
        (COMPANY_UPDATED, "Company Updated"),
        (COMPANY_VERIFIED, "Company Verified"),
        
        (TEAM_MEMBER_INVITED, "Team Member Invited"),
        (TEAM_MEMBER_JOINED, "Team Member Joined"),
        (TEAM_MEMBER_REMOVED, "Team Member Removed"),
        (TEAM_MEMBER_UPDATED, "Team Member Updated"),
        
        (INVOICE_GENERATED, "Invoice Generated"),
        (PAYMENT_METHOD_ADDED, "Payment Method Added"),
        (PAYMENT_METHOD_REMOVED, "Payment Method Removed"),
        
        (SYSTEM_CONFIG_CHANGED, "System Config Changed"),
        (SERVICE_INCIDENT_OPENED, "Service Incident Opened"),
        (SERVICE_INCIDENT_UPDATED, "Service Incident Updated"),
        (API_KEY_CREATED, "API Key Created"),
        (API_KEY_REVOKED, "API Key Revoked"),

        (AGREEMENT_ACCEPTED, "Agreement Accepted"),
        (AGREEMENT_SIGN_INITIATED, "Agreement Sign Initiated"),
        (AGREEMENT_SIGNED, "Agreement Signed"),
        (AGREEMENT_SIGN_FAILED, "Agreement Sign Failed"),
        (AGREEMENT_VERSION_UPDATED, "Agreement Version Updated"),
        (COMPANY_STAMP_UPLOADED, "Company Stamp Uploaded"),

        (INFLUENCER_SAVED, "Influencer Saved"),
        (REFERRAL_ATTACHED, "Referral Attached"),
        (REFERRAL_COMMISSION_CANCELLED, "Referral Commission Cancelled"),
        (REFERRAL_PAYOUT_RECORDED, "Referral Payout Recorded"),
        (INFLUENCER_INVITED, "Influencer Invited"),
        (INFLUENCER_DETAILS_SUBMITTED, "Influencer Details Submitted"),
        (INFLUENCER_DETAILS_REVIEWED, "Influencer Details Reviewed"),
        (INFLUENCER_DATA_VIEWED, "Influencer Identity/Bank Data Viewed"),
        (INFLUENCER_AGREEMENT_ISSUED, "Influencer Agreement Issued"),
        (INFLUENCER_AGREEMENT_SIGNED, "Influencer Agreement Signed"),
        (INFLUENCER_ACTIVATED, "Influencer Referral Link Activated"),
    ]


class AuditLogSeverity:
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"
    
    CHOICES = [
        (INFO, "Info"),
        (WARNING, "Warning"),
        (ERROR, "Error"),
        (CRITICAL, "Critical"),
    ]


class AgreementType:
    PRIVACY_TERMS = "PRIVACY_TERMS"
    AI_DISCLOSURE = "AI_DISCLOSURE"
    B2B_AGREEMENT = "B2B_AGREEMENT"
    DPA = "DPA"
    B2C_AGREEMENT = "B2C_AGREEMENT"
    CANDIDATE_CONSENT = "CANDIDATE_CONSENT"

    CHOICES = [
        (PRIVACY_TERMS, "Privacy Policy & Terms of Use"),
        (AI_DISCLOSURE, "AI Transparency & Disclosure Notice"),
        (B2B_AGREEMENT, "B2B Agreement"),
        (DPA, "Data Processing Agreement"),
        (B2C_AGREEMENT, "B2C Agreement"),
        (CANDIDATE_CONSENT, "Candidate Consent Form"),
    ]

    # Which agreements are blocking/binding via OTP signature vs. informational checkbox.
    OTP_TYPES = {B2B_AGREEMENT, DPA, B2C_AGREEMENT, CANDIDATE_CONSENT}
    CHECKBOX_TYPES = {PRIVACY_TERMS, AI_DISCLOSURE}


class AgreementMethod:
    CHECKBOX = "CHECKBOX"
    OTP_SIGNATURE = "OTP_SIGNATURE"

    CHOICES = [
        (CHECKBOX, "Checkbox"),
        (OTP_SIGNATURE, "OTP Signature"),
    ]


class AgreementStatus:
    PENDING = "PENDING"
    SIGNED = "SIGNED"
    SUPERSEDED = "SUPERSEDED"

    CHOICES = [
        (PENDING, "Pending"),
        (SIGNED, "Signed"),
        (SUPERSEDED, "Superseded"),
    ]
