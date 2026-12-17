"""Training recommendations for the Assessment Report's Improvement Plan.

Wording follows "MeritLense - Improvement Plan: Final Implementation
Specification & Approved Wording" (28 Nov 2026). Each confirmed competency
gap gets one card: the gap, the actual assessment result, the recorded
evidence, the existing Risk Indicator level, training targeted to the exact
question(s) that fell short (12 Dec 2026: that question's approved task and
procedure, with the role's competency module only as a broader option), why
that training addresses the recorded evidence, and a reassessment step.

These are recommendations only: nothing here records, implies or assumes
that training has taken place. Nothing here scores, re-scores or sets a
level - every value on a card is taken from the existing assessment output.
"""
import re

SAFETY = "SAFETY"
HYGIENE = "HYGIENE"
COMMUNICATION = "COMMUNICATION"
PRACTICAL_TASKS = "PRACTICAL_TASKS"
BEHAVIORAL = "BEHAVIORAL"

RISK_KEY_TO_DIMENSION = {
    "safety_risk": SAFETY,
    "hygiene_risk": HYGIENE,
    "communication_risk": COMMUNICATION,
    "practical_tasks_risk": PRACTICAL_TASKS,
    "integrity_risk": BEHAVIORAL,
}
DIMENSION_TO_RISK_KEY = {dimension: risk_key for risk_key, dimension in RISK_KEY_TO_DIMENSION.items()}

# Spec section 6: the 21 roles mapped to the 11 specialized role groups.
ROLE_GROUPS = {
    "child_caregiver": "child_care",
    "elderly_caregiver": "elderly_care",
    "elderly_medical_support": "elderly_care",
    "home_care_assistant": "elderly_care",
    "special_needs_caregiver": "special_needs_care",
    "nursing_assistant": "patient_care",
    "basic_patient_support": "patient_care",
    "domestic_worker": "household",
    "domestic_worker_cooking": "household",  # Cooking (Household), COOK1.0 - inactive until approved
    "hotel_housekeeper": "hospitality",
    "front_desk_agent": "hospitality",
    "restaurant_staff": "hospitality",
    "commercial_cleaner": "cleaning",
    "industrial_cleaner": "cleaning",
    "security_guard": "security",
    "event_security": "security",
    "driver": "driving",
    "warehouse_staff": "industrial",
    "general_labor": "industrial",
    "skilled_trades": "industrial",
    "farm_worker": "agriculture",
    "livestock_support": "agriculture",
}

# Spec section 9: groups whose recommendations carry the healthcare and
# care-related safeguard notice.
CARE_ROLE_GROUPS = {"child_care", "elderly_care", "special_needs_care", "patient_care"}

# Spec section 6.A - General: fallback only where a role group has no
# specific wording for that competency. (English, Arabic).
DEFAULT_TRAINING_AREAS = {
    SAFETY: (
        "Workplace safety and hazard-awareness training",
        "تدريب على السلامة في مكان العمل والتعرّف على المخاطر",
    ),
    HYGIENE: (
        "Hygiene and cleanliness standards training",
        "تدريب على معايير النظافة والصحة العامة",
    ),
    COMMUNICATION: (
        "Professional communication training",
        "تدريب على التواصل المهني",
    ),
    PRACTICAL_TASKS: (
        "Practical, hands-on training in the role's core tasks",
        "تدريب عملي على المهام الأساسية للوظيفة",
    ),
    BEHAVIORAL: (
        "Professional conduct and workplace ethics training",
        "تدريب على السلوك المهني وأخلاقيات العمل",
    ),
}

# Spec section 6.B-L.
ROLE_GROUP_TRAINING_AREAS = {
    "child_care": {
        SAFETY: (
            "Specialized child-safety training (supervision, home hazards and first aid for children)",
            "تدريب متخصص على سلامة الأطفال (الإشراف، ومخاطر المنزل، والإسعافات الأولية للأطفال)",
        ),
        HYGIENE: (
            "Child hygiene and safe food-handling training",
            "تدريب على نظافة الأطفال والتعامل الآمن مع الطعام",
        ),
        COMMUNICATION: (
            "Professional communication training, including communication with children and parents",
            "تدريب على التواصل المهني، بما في ذلك التواصل مع الأطفال وأولياء الأمور",
        ),
        PRACTICAL_TASKS: (
            "Practical training in daily childcare tasks (feeding, bathing and daily routines)",
            "تدريب عملي على مهام رعاية الأطفال اليومية (الإطعام، والاستحمام، والروتين اليومي)",
        ),
        BEHAVIORAL: (
            "Child-protection and professional conduct training",
            "تدريب على حماية الطفل والسلوك المهني",
        ),
    },
    "elderly_care": {
        SAFETY: (
            "Elderly-care safety training (fall prevention, safe moving and handling, and emergency response)",
            "تدريب على السلامة في رعاية كبار السن (الوقاية من السقوط، والنقل والتحريك الآمن، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "Personal-care hygiene and infection-prevention training",
            "تدريب على النظافة في الرعاية الشخصية والوقاية من العدوى",
        ),
        COMMUNICATION: (
            "Professional communication training for elderly care (patient and respectful communication)",
            "تدريب على التواصل المهني في رعاية كبار السن (التواصل بصبر واحترام)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in daily care tasks (personal care, mobility support and supporting "
            "medication routines in accordance with care plans and qualified instructions)",
            "تدريب عملي على مهام الرعاية اليومية (الرعاية الشخصية، ودعم الحركة، ومساندة إجراءات الأدوية "
            "وفقاً لخطة الرعاية وتعليمات المختصين)",
        ),
        BEHAVIORAL: (
            "Dignity, patience and professional conduct in care training",
            "تدريب على صون الكرامة والصبر والسلوك المهني في الرعاية",
        ),
    },
    "special_needs_care": {
        SAFETY: (
            "Special-needs care safety training (safe handling, supervision and emergency response)",
            "تدريب على السلامة في رعاية ذوي الاحتياجات الخاصة (التعامل الآمن، والإشراف، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "Personal-care hygiene and infection-prevention training",
            "تدريب على النظافة في الرعاية الشخصية والوقاية من العدوى",
        ),
        COMMUNICATION: (
            "Communication training for supporting people with special needs",
            "تدريب على التواصل في دعم ذوي الاحتياجات الخاصة",
        ),
        PRACTICAL_TASKS: (
            "Practical training in daily care tasks for people with special needs",
            "تدريب عملي على مهام الرعاية اليومية لذوي الاحتياجات الخاصة",
        ),
        BEHAVIORAL: (
            "Dignity, patience and professional conduct in care training",
            "تدريب على صون الكرامة والصبر والسلوك المهني في الرعاية",
        ),
    },
    "patient_care": {
        SAFETY: (
            "Patient-safety training (safe handling, recognising warning signs and emergency response)",
            "تدريب على سلامة المرضى (التعامل الآمن، والتعرّف على العلامات التحذيرية، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "Infection-prevention and clinical hygiene training",
            "تدريب على الوقاية من العدوى والنظافة في بيئة الرعاية الصحية",
        ),
        COMMUNICATION: (
            "Professional communication training with patients and medical staff",
            "تدريب على التواصل المهني مع المرضى والطاقم الطبي",
        ),
        PRACTICAL_TASKS: (
            "Practical training in basic patient-care tasks",
            "تدريب عملي على مهام رعاية المرضى الأساسية",
        ),
        # Role-specific Behavioral, Communication and Hygiene wording added
        # 30 Nov 2026 for every combination that used the general wording,
        # each reviewed against its GOV2.0 questions' expected points.
        BEHAVIORAL: (
            "Professional conduct training in patient care (accurate and honest care records, patient "
            "confidentiality and dignity, professional boundaries, and working only within the assigned role)",
            "تدريب على السلوك المهني في رعاية المرضى (سجلات رعاية دقيقة وصادقة، وسرية معلومات المرضى وصون "
            "كرامتهم، والحدود المهنية، والعمل ضمن حدود الدور المكلّف به فقط)",
        ),
    },
    "household": {
        SAFETY: (
            "Household safety training (cleaning chemicals, electrical and kitchen safety)",
            "تدريب على السلامة المنزلية (مواد التنظيف، والسلامة الكهربائية، وسلامة المطبخ)",
        ),
        # Hygiene & Standards and Communication Ability (manager's final
        # requirements, 30 Nov 2026): Hygiene is a Critical competency for
        # this role in GOV2.0, so a confirmed gap needs its own household
        # wording rather than the general fallback.
        # Reviewed 30 Nov 2026 against the GOV2.0 Housekeeper questions'
        # expected points (HK-HYG-*, HK-COM-*).
        HYGIENE: (
            "Household hygiene training (separate cloths and tools for the toilet, bathroom and kitchen; cleaning "
            "before disinfecting and keeping to the product's contact time; working from clean to dirty areas; and "
            "hygienic handling of linen and cleaning cloths)",
            "تدريب على النظافة المنزلية (أقمشة وأدوات منفصلة للمرحاض والحمّام والمطبخ، والتنظيف قبل التطهير "
            "مع الالتزام بمدة تأثير المنتج، والعمل من المناطق النظيفة إلى المتسخة، والتعامل الصحي مع البياضات "
            "وأقمشة التنظيف)",
        ),
        COMMUNICATION: (
            "Communication training for domestic workers (repeating back the family's instructions and asking when "
            "something is unclear, reporting problems and damage early and factually, and agreeing priorities when "
            "time is short)",
            "تدريب على التواصل للعاملة المنزلية (إعادة تعليمات الأسرة للتأكد من فهمها والسؤال عند عدم الوضوح، "
            "والإبلاغ المبكر والدقيق عن المشكلات والأضرار، والاتفاق على الأولويات عند ضيق الوقت)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in household tasks (cleaning, laundry and kitchen work)",
            "تدريب عملي على المهام المنزلية (التنظيف، والغسيل، وأعمال المطبخ)",
        ),
        # Household behavioral wording (manager's final adjustments, 29 Nov
        # 2026): specific to the Domestic Worker (عاملة منزلية) role.
        BEHAVIORAL: (
            "Professional conduct training for domestic workers (honesty and trustworthiness, respect for the "
            "family's privacy and property, and following household rules and instructions)",
            "تدريب على السلوك المهني للعاملة المنزلية (الأمانة والجدارة بالثقة، واحترام خصوصية الأسرة "
            "وممتلكاتها، والالتزام بقواعد المنزل وتعليماته)",
        ),
    },
    "hospitality": {
        SAFETY: (
            "Hospitality safety training (chemicals, slips and falls, and guest safety)",
            "تدريب على السلامة في قطاع الضيافة (المواد الكيميائية، والانزلاق والسقوط، وسلامة الضيوف)",
        ),
        HYGIENE: (
            "Hospitality hygiene standards training",
            "تدريب على معايير النظافة في قطاع الضيافة",
        ),
        COMMUNICATION: (
            "Guest-service communication training",
            "تدريب على التواصل في خدمة الضيوف",
        ),
        PRACTICAL_TASKS: (
            "Practical training in the role's service standards and procedures",
            "تدريب عملي على معايير الخدمة وإجراءات العمل للوظيفة",
        ),
        BEHAVIORAL: (
            "Professional conduct training in hospitality (honesty with guests' property and valuables, guest "
            "privacy, following service and billing policies, and accepting feedback and correcting work)",
            "تدريب على السلوك المهني في قطاع الضيافة (الأمانة في التعامل مع ممتلكات الضيوف ومقتنياتهم الثمينة، "
            "واحترام خصوصية الضيوف، والالتزام بسياسات الخدمة والفوترة، وتقبّل الملاحظات وتصحيح العمل)",
        ),
    },
    "cleaning": {
        SAFETY: (
            "Cleaning chemicals and equipment safety training",
            "تدريب على السلامة في استخدام مواد ومعدات التنظيف",
        ),
        # Hygiene is a Critical competency for both cleaning roles in GOV2.0
        # (coverage review, 30 Nov 2026). Wording reviewed against the
        # commercial and industrial cleaner questions' expected points.
        HYGIENE: (
            "Cleaning hygiene standards training (colour-coded cloths and zone-specific tools, cleaning before "
            "disinfecting with the correct contact time, reprocessing mops and cloths, safe handling of sanitary "
            "waste and spills, and decontaminating equipment before it moves to a clean area)",
            "تدريب على معايير النظافة في أعمال التنظيف (أقمشة مميّزة بالألوان وأدوات مخصصة لكل منطقة، "
            "والتنظيف قبل التطهير مع الالتزام بمدة التأثير الصحيحة، وإعادة معالجة الممسحات والأقمشة، والتعامل الآمن "
            "مع النفايات الصحية والانسكابات، وإزالة التلوث عن المعدات قبل نقلها إلى منطقة نظيفة)",
        ),
        COMMUNICATION: (
            "Communication training for cleaning staff (warning people about wet floors and closed areas, reporting "
            "defects, damage and supply shortages factually, confirming changed priorities with the supervisor, and "
            "handling client requests within the agreed scope)",
            "تدريب على التواصل لعاملي التنظيف (تنبيه الأشخاص إلى الأرضيات المبللة والمناطق المغلقة، والإبلاغ الدقيق "
            "عن الأعطال والأضرار ونقص المستلزمات، وتأكيد الأولويات المعدّلة مع المشرف، والتعامل مع طلبات العملاء "
            "ضمن نطاق العمل المتفق عليه)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in cleaning methods and equipment",
            "تدريب عملي على أساليب ومعدات التنظيف",
        ),
        BEHAVIORAL: (
            "Professional conduct training for cleaning staff (honest work records, handling lost property and "
            "confidential papers correctly, reporting damage, and refusing unsafe or unapproved shortcuts)",
            "تدريب على السلوك المهني لعاملي التنظيف (سجلات عمل صادقة، والتعامل الصحيح مع المفقودات والأوراق "
            "السرية، والإبلاغ عن الأضرار، ورفض الطرق المختصرة غير الآمنة أو غير المعتمدة)",
        ),
    },
    "security": {
        SAFETY: (
            "Security and emergency-response training",
            "تدريب على الأمن والاستجابة للطوارئ",
        ),
        COMMUNICATION: (
            "Incident reporting and professional communication training",
            "تدريب على الإبلاغ عن الحوادث والتواصل المهني",
        ),
        PRACTICAL_TASKS: (
            "Practical training in patrols, access control and incident handling",
            "تدريب عملي على الدوريات وضبط الدخول والتعامل مع الحوادث",
        ),
        BEHAVIORAL: (
            "Integrity and professional conduct training for security staff",
            "تدريب على النزاهة والسلوك المهني لأفراد الأمن",
        ),
    },
    "driving": {
        SAFETY: (
            "Defensive-driving and road-safety training",
            "تدريب على القيادة الوقائية والسلامة على الطريق",
        ),
        COMMUNICATION: (
            "Communication training for drivers (reporting delays, route changes and vehicle defects promptly "
            "through the approved channel, giving passengers clear safety instructions, and a complete end-of-shift "
            "handover)",
            "تدريب على التواصل للسائقين (الإبلاغ الفوري عن التأخير وتغييرات المسار وأعطال المركبة عبر القناة "
            "المعتمدة، وإعطاء الركاب تعليمات سلامة واضحة، والتسليم الكامل في نهاية المناوبة)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in vehicle checks, route planning and passenger or cargo handling",
            "تدريب عملي على فحص المركبة وتخطيط المسار والتعامل مع الركاب أو الحمولة",
        ),
        BEHAVIORAL: (
            "Professional conduct and responsibility training for drivers",
            "تدريب على السلوك المهني والمسؤولية للسائقين",
        ),
    },
    "industrial": {
        SAFETY: (
            "Occupational health and safety training (PPE, manual handling and equipment safety)",
            "تدريب على الصحة والسلامة المهنية (معدات الوقاية الشخصية، والمناولة اليدوية، وسلامة المعدات)",
        ),
        COMMUNICATION: (
            "Workplace communication training (reporting discrepancies, damage and hazards with the exact location "
            "and facts, confirming changed instructions before acting, asking for help with unsafe tasks, and a "
            "clear shift handover)",
            "تدريب على التواصل في مكان العمل (الإبلاغ عن الفروقات والأضرار والمخاطر مع تحديد الموقع والوقائع بدقة، "
            "والتأكد من التعليمات المعدّلة قبل التنفيذ، وطلب المساعدة في المهام غير الآمنة، والتسليم الواضح بين "
            "المناوبات)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in the role's tools, equipment and work procedures",
            "تدريب عملي على أدوات الوظيفة ومعداتها وإجراءات العمل",
        ),
        BEHAVIORAL: (
            "Integrity and professional conduct training (accurate records, reporting mistakes and damage honestly, "
            "never using another person's authorization, and refusing pressure to skip safety steps)",
            "تدريب على النزاهة والسلوك المهني (سجلات دقيقة، والإبلاغ الصادق عن الأخطاء والأضرار، وعدم استخدام "
            "تصريح شخص آخر أبدًا، ورفض الضغوط لتجاوز خطوات السلامة)",
        ),
    },
    "agriculture": {
        SAFETY: (
            "Farm safety training (machinery, chemicals and animal handling)",
            "تدريب على السلامة في المزارع (الآلات، والمواد الكيميائية، والتعامل مع الحيوانات)",
        ),
        HYGIENE: (
            "Farm hygiene and animal-welfare standards training",
            "تدريب على معايير النظافة ورعاية الحيوان في المزارع",
        ),
        COMMUNICATION: (
            "Farm communication training (reporting crop, animal-health and equipment problems with the location "
            "and observed signs, clarifying unclear instructions before acting, and a complete shift handover)",
            "تدريب على التواصل في المزارع (الإبلاغ عن مشكلات المحاصيل وصحة الحيوانات والمعدات مع تحديد الموقع "
            "والعلامات الملاحظة، وتوضيح التعليمات غير الواضحة قبل التنفيذ، والتسليم الكامل بين المناوبات)",
        ),
        PRACTICAL_TASKS: (
            "Practical training in daily farm and animal-care tasks",
            "تدريب عملي على مهام المزرعة ورعاية الحيوانات اليومية",
        ),
        BEHAVIORAL: (
            "Integrity and animal-welfare conduct training (accurate harvest, count and treatment records, "
            "reporting mistakes and welfare concerns honestly, and never using another person's authorization)",
            "تدريب على النزاهة والسلوك المهني ورعاية الحيوان (سجلات دقيقة للحصاد والأعداد والعلاجات، والإبلاغ "
            "الصادق عن الأخطاء ومخاوف رعاية الحيوان، وعدم استخدام تصريح شخص آخر أبدًا)",
        ),
    },
}

# The "[relevant skill]" slot of the approved "Why This Training?" template:
# the skill each approved training area focuses on, restated from that
# area's own wording. Same keys as the training areas above.
DEFAULT_TRAINING_FOCUS = {
    SAFETY: ("workplace safety and hazard-awareness skills", "مهارات السلامة في مكان العمل والتعرّف على المخاطر"),
    HYGIENE: ("the hygiene and cleanliness standards", "معايير النظافة والصحة العامة"),
    COMMUNICATION: ("the professional communication skills", "مهارات التواصل المهني"),
    PRACTICAL_TASKS: ("the practical skills in the role's core tasks", "المهارات العملية في المهام الأساسية للوظيفة"),
    BEHAVIORAL: ("the professional conduct and workplace ethics", "مهارات السلوك المهني وأخلاقيات العمل"),
}

ROLE_GROUP_TRAINING_FOCUS = {
    "child_care": {
        SAFETY: (
            "the child-safety skills (supervision, home hazards and first aid for children)",
            "مهارات سلامة الأطفال (الإشراف، ومخاطر المنزل، والإسعافات الأولية للأطفال)",
        ),
        HYGIENE: ("the child hygiene and safe food-handling practices", "ممارسات نظافة الأطفال والتعامل الآمن مع الطعام"),
        COMMUNICATION: (
            "the professional communication skills with children and parents",
            "مهارات التواصل المهني مع الأطفال وأولياء الأمور",
        ),
        PRACTICAL_TASKS: (
            "the daily childcare skills (feeding, bathing and daily routines)",
            "مهارات رعاية الأطفال اليومية (الإطعام، والاستحمام، والروتين اليومي)",
        ),
        BEHAVIORAL: ("the child-protection and professional conduct standards", "معايير حماية الطفل والسلوك المهني"),
    },
    "elderly_care": {
        SAFETY: (
            "the elderly-care safety skills (fall prevention, safe moving and handling, and emergency response)",
            "مهارات السلامة في رعاية كبار السن (الوقاية من السقوط، والنقل والتحريك الآمن، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "the personal-care hygiene and infection-prevention practices",
            "ممارسات النظافة في الرعاية الشخصية والوقاية من العدوى",
        ),
        COMMUNICATION: ("the patient and respectful communication skills", "مهارات التواصل بصبر واحترام"),
        PRACTICAL_TASKS: (
            "the daily care skills (personal care, mobility support and supporting medication routines in "
            "accordance with care plans and qualified instructions)",
            "مهارات الرعاية اليومية (الرعاية الشخصية، ودعم الحركة، ومساندة إجراءات الأدوية وفقاً لخطة الرعاية "
            "وتعليمات المختصين)",
        ),
        BEHAVIORAL: (
            "the dignity, patience and professional conduct standards in care",
            "معايير صون الكرامة والصبر والسلوك المهني في الرعاية",
        ),
    },
    "special_needs_care": {
        SAFETY: (
            "the special-needs care safety skills (safe handling, supervision and emergency response)",
            "مهارات السلامة في رعاية ذوي الاحتياجات الخاصة (التعامل الآمن، والإشراف، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "the personal-care hygiene and infection-prevention practices",
            "ممارسات النظافة في الرعاية الشخصية والوقاية من العدوى",
        ),
        COMMUNICATION: (
            "the communication skills for supporting people with special needs",
            "مهارات التواصل في دعم ذوي الاحتياجات الخاصة",
        ),
        PRACTICAL_TASKS: (
            "the daily care skills for people with special needs",
            "مهارات الرعاية اليومية لذوي الاحتياجات الخاصة",
        ),
        BEHAVIORAL: (
            "the dignity, patience and professional conduct standards in care",
            "معايير صون الكرامة والصبر والسلوك المهني في الرعاية",
        ),
    },
    "patient_care": {
        SAFETY: (
            "the patient-safety skills (safe handling, recognising warning signs and emergency response)",
            "مهارات سلامة المرضى (التعامل الآمن، والتعرّف على العلامات التحذيرية، والاستجابة للطوارئ)",
        ),
        HYGIENE: (
            "the infection-prevention and clinical hygiene practices",
            "ممارسات الوقاية من العدوى والنظافة في بيئة الرعاية الصحية",
        ),
        COMMUNICATION: (
            "the professional communication skills with patients and medical staff",
            "مهارات التواصل المهني مع المرضى والطاقم الطبي",
        ),
        PRACTICAL_TASKS: ("the basic patient-care skills", "مهارات رعاية المرضى الأساسية"),
        BEHAVIORAL: (
            "the professional conduct standards in patient care (honest records, confidentiality and dignity, "
            "professional boundaries, and working within the assigned role)",
            "معايير السلوك المهني في رعاية المرضى (السجلات الصادقة، والسرية وصون الكرامة، والحدود المهنية، "
            "والعمل ضمن حدود الدور المكلّف به)",
        ),
    },
    "household": {
        SAFETY: (
            "the household safety skills (cleaning chemicals, electrical and kitchen safety)",
            "مهارات السلامة المنزلية (مواد التنظيف، والسلامة الكهربائية، وسلامة المطبخ)",
        ),
        HYGIENE: (
            "the household hygiene practices (separate cloths and tools for the toilet, bathroom and kitchen, "
            "cleaning before disinfecting, working from clean to dirty areas, and hygienic handling of linen and "
            "cloths)",
            "ممارسات النظافة المنزلية (أقمشة وأدوات منفصلة للمرحاض والحمّام والمطبخ، والتنظيف قبل التطهير، "
            "والعمل من المناطق النظيفة إلى المتسخة، والتعامل الصحي مع البياضات والأقمشة)",
        ),
        COMMUNICATION: (
            "the communication skills for domestic workers (confirming instructions, reporting problems and damage "
            "factually, and agreeing priorities)",
            "مهارات التواصل للعاملة المنزلية (التأكد من فهم التعليمات، والإبلاغ الدقيق عن المشكلات والأضرار، "
            "والاتفاق على الأولويات)",
        ),
        PRACTICAL_TASKS: (
            "the household task skills (cleaning, laundry and kitchen work)",
            "مهارات المهام المنزلية (التنظيف، والغسيل، وأعمال المطبخ)",
        ),
        BEHAVIORAL: (
            "the professional conduct standards for domestic workers (honesty and trustworthiness, respect for "
            "the family's privacy and property, and following household rules and instructions)",
            "معايير السلوك المهني للعاملة المنزلية (الأمانة والجدارة بالثقة، واحترام خصوصية الأسرة وممتلكاتها، "
            "والالتزام بقواعد المنزل وتعليماته)",
        ),
    },
    "hospitality": {
        SAFETY: (
            "the hospitality safety skills (chemicals, slips and falls, and guest safety)",
            "مهارات السلامة في قطاع الضيافة (المواد الكيميائية، والانزلاق والسقوط، وسلامة الضيوف)",
        ),
        HYGIENE: ("the hospitality hygiene standards", "معايير النظافة في قطاع الضيافة"),
        COMMUNICATION: ("the guest-service communication skills", "مهارات التواصل في خدمة الضيوف"),
        PRACTICAL_TASKS: ("the service standards and procedures", "معايير الخدمة وإجراءات العمل"),
        BEHAVIORAL: (
            "the professional conduct standards in hospitality (honesty with guests' property, guest privacy, "
            "service and billing policies, and correcting work after feedback)",
            "معايير السلوك المهني في قطاع الضيافة (الأمانة في التعامل مع ممتلكات الضيوف، وخصوصية الضيوف، "
            "وسياسات الخدمة والفوترة، وتصحيح العمل بعد الملاحظات)",
        ),
    },
    "cleaning": {
        SAFETY: ("the safe use of cleaning chemicals and equipment", "مهارات الاستخدام الآمن لمواد ومعدات التنظيف"),
        HYGIENE: (
            "the cleaning hygiene standards (colour-coded and zone-specific tools, cleaning before disinfecting, "
            "reprocessing mops and cloths, and safe handling of sanitary waste and spills)",
            "معايير النظافة في أعمال التنظيف (الأدوات المميّزة بالألوان والمخصصة لكل منطقة، والتنظيف قبل التطهير، "
            "وإعادة معالجة الممسحات والأقمشة، والتعامل الآمن مع النفايات الصحية والانسكابات)",
        ),
        COMMUNICATION: (
            "the communication skills for cleaning staff (safety warnings, factual reporting of defects and "
            "shortages, and confirming priorities and scope)",
            "مهارات التواصل لعاملي التنظيف (تنبيهات السلامة، والإبلاغ الدقيق عن الأعطال ونقص المستلزمات، "
            "وتأكيد الأولويات ونطاق العمل)",
        ),
        BEHAVIORAL: (
            "the professional conduct standards for cleaning staff (honest records, lost property and "
            "confidentiality, reporting damage, and refusing unsafe shortcuts)",
            "معايير السلوك المهني لعاملي التنظيف (السجلات الصادقة، والمفقودات والسرية، والإبلاغ عن الأضرار، "
            "ورفض الطرق المختصرة غير الآمنة)",
        ),
        PRACTICAL_TASKS: ("the cleaning methods and equipment skills", "مهارات أساليب ومعدات التنظيف"),
    },
    "security": {
        SAFETY: ("the security and emergency-response skills", "مهارات الأمن والاستجابة للطوارئ"),
        COMMUNICATION: (
            "the incident-reporting and professional communication skills",
            "مهارات الإبلاغ عن الحوادث والتواصل المهني",
        ),
        PRACTICAL_TASKS: (
            "the patrol, access-control and incident-handling skills",
            "مهارات الدوريات وضبط الدخول والتعامل مع الحوادث",
        ),
        BEHAVIORAL: (
            "the integrity and professional conduct standards for security staff",
            "معايير النزاهة والسلوك المهني لأفراد الأمن",
        ),
    },
    "driving": {
        SAFETY: ("the defensive-driving and road-safety skills", "مهارات القيادة الوقائية والسلامة على الطريق"),
        COMMUNICATION: (
            "the communication skills for drivers (prompt reporting of delays and defects, clear passenger "
            "instructions, and shift handover)",
            "مهارات التواصل للسائقين (الإبلاغ الفوري عن التأخير والأعطال، وتعليمات الركاب الواضحة، والتسليم بين "
            "المناوبات)",
        ),
        PRACTICAL_TASKS: (
            "the vehicle-check, route-planning and passenger or cargo handling skills",
            "مهارات فحص المركبة وتخطيط المسار والتعامل مع الركاب أو الحمولة",
        ),
        BEHAVIORAL: (
            "the professional conduct and responsibility standards for drivers",
            "معايير السلوك المهني والمسؤولية للسائقين",
        ),
    },
    "industrial": {
        SAFETY: (
            "the occupational health and safety skills (PPE, manual handling and equipment safety)",
            "مهارات الصحة والسلامة المهنية (معدات الوقاية الشخصية، والمناولة اليدوية، وسلامة المعدات)",
        ),
        PRACTICAL_TASKS: (
            "the skills in the role's tools, equipment and work procedures",
            "مهارات استخدام أدوات الوظيفة ومعداتها وإجراءات العمل",
        ),
        COMMUNICATION: (
            "the workplace communication skills (factual reporting of discrepancies and hazards, confirming "
            "changed instructions, and shift handover)",
            "مهارات التواصل في مكان العمل (الإبلاغ الدقيق عن الفروقات والمخاطر، والتأكد من التعليمات المعدّلة، "
            "والتسليم بين المناوبات)",
        ),
        BEHAVIORAL: (
            "the integrity and professional conduct standards (accurate records, honest reporting of mistakes, "
            "and never using another person's authorization)",
            "معايير النزاهة والسلوك المهني (السجلات الدقيقة، والإبلاغ الصادق عن الأخطاء، وعدم استخدام تصريح "
            "شخص آخر)",
        ),
    },
    "agriculture": {
        SAFETY: (
            "the farm safety skills (machinery, chemicals and animal handling)",
            "مهارات السلامة في المزارع (الآلات، والمواد الكيميائية، والتعامل مع الحيوانات)",
        ),
        HYGIENE: ("the farm hygiene and animal-welfare standards", "معايير النظافة ورعاية الحيوان في المزارع"),
        PRACTICAL_TASKS: ("the daily farm and animal-care skills", "مهارات المزرعة ورعاية الحيوانات اليومية"),
        COMMUNICATION: (
            "the farm communication skills (reporting crop, animal and equipment problems, clarifying "
            "instructions, and shift handover)",
            "مهارات التواصل في المزارع (الإبلاغ عن مشكلات المحاصيل والحيوانات والمعدات، وتوضيح التعليمات، "
            "والتسليم بين المناوبات)",
        ),
        BEHAVIORAL: (
            "the integrity and animal-welfare conduct standards (accurate records, honest reporting, and never "
            "using another person's authorization)",
            "معايير النزاهة والسلوك المهني ورعاية الحيوان (السجلات الدقيقة، والإبلاغ الصادق، وعدم استخدام تصريح "
            "شخص آخر)",
        ),
    },
}

# Role-specific wording that takes precedence over its role group's, where
# one role in a group needs more specific wording than the group's other
# roles. Hotel Housekeeper Communication: the manager's Candidate
# Comparison clarification (1 Dec 2026) - supervisor instructions, guests
# and reporting workplace issues, not only guest service.
ROLE_TRAINING_AREAS = {
    "hotel_housekeeper": {
        COMMUNICATION: (
            "Professional communication in hospitality (understanding supervisor instructions, communicating "
            "with guests, and reporting workplace issues)",
            "تدريب على التواصل المهني في قطاع الضيافة (فهم تعليمات المشرف، والتواصل مع الضيوف، والإبلاغ عن "
            "مشكلات العمل)",
        ),
    },
    # Cooking (Household): the Training Mapping modules of the authoring
    # handoff (English as authored; Arabic pending the bilingual review).
    "domestic_worker_cooking": {
        SAFETY: (
            "Kitchen Safety Awareness: Gas, Fire, Electrical Appliances & Burns",
            "التوعية بالسلامة في المطبخ: الغاز والحريق والأجهزة الكهربائية والحروق",
        ),
        PRACTICAL_TASKS: (
            "Basic Home Cooking: Preparation, Cooking Methods & Meal Organization",
            "أساسيات الطبخ المنزلي: التحضير وطرق الطهي وتنظيم الوجبات",
        ),
        HYGIENE: (
            "Food Hygiene: Handwashing, Cross-Contamination & Safe Storage",
            "نظافة الغذاء: غسل اليدين ومنع التلوث المتبادل والتخزين الآمن",
        ),
        BEHAVIORAL: (
            "Workplace Responsibility: Instructions, Errors & Reporting",
            "المسؤولية في العمل: اتباع التعليمات والتعامل مع الأخطاء والإبلاغ عنها",
        ),
        COMMUNICATION: (
            "Household Meal Communication: Clarification, Preferences & Updates",
            "التواصل بشأن وجبات المنزل: الاستيضاح والتفضيلات وإبلاغ المستجدات",
        ),
    },
}

ROLE_TRAINING_FOCUS = {
    "domestic_worker_cooking": {
        SAFETY: (
            "the kitchen safety skills (gas, fire, electrical appliances and burns)",
            "مهارات السلامة في المطبخ (الغاز والحريق والأجهزة الكهربائية والحروق)",
        ),
        PRACTICAL_TASKS: (
            "the home cooking skills (preparation, cooking methods and meal organization)",
            "مهارات الطبخ المنزلي (التحضير وطرق الطهي وتنظيم الوجبات)",
        ),
        HYGIENE: (
            "the food hygiene practices (handwashing, cross-contamination and safe storage)",
            "ممارسات نظافة الغذاء (غسل اليدين ومنع التلوث المتبادل والتخزين الآمن)",
        ),
        BEHAVIORAL: (
            "the workplace responsibility standards (following instructions, handling errors and reporting)",
            "معايير المسؤولية في العمل (اتباع التعليمات والتعامل مع الأخطاء والإبلاغ عنها)",
        ),
        COMMUNICATION: (
            "the household meal communication skills (clarification, preferences and updates)",
            "مهارات التواصل بشأن وجبات المنزل (الاستيضاح والتفضيلات وإبلاغ المستجدات)",
        ),
    },
    "hotel_housekeeper": {
        COMMUNICATION: (
            "the professional communication skills for hotel housekeeping (understanding supervisor instructions, "
            "communicating with guests, and reporting workplace issues)",
            "مهارات التواصل المهني لعاملة النظافة الفندقية (فهم تعليمات المشرف، والتواصل مع الضيوف، والإبلاغ عن "
            "مشكلات العمل)",
        ),
    },
}

RISK_LEVEL_DISPLAY = {
    "High": ("High", "مرتفع"),
    "Medium": ("Medium", "متوسط"),
    "Low": ("Low", "منخفض"),
}
PRIORITY_DISPLAY = {
    "High": ("High", "مرتفعة"),
    "Medium": ("Medium", "متوسطة"),
    "Low": ("Low", "منخفضة"),
}

# Spec section 7: required competencies whose level could not be
# determined. NOT skills gaps; never carry a training recommendation.
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
NOT_ASSESSED = "NOT_ASSESSED"
LOW_CONFIDENCE = "LOW_CONFIDENCE"

EVIDENCE_LIMIT_STATUS_DISPLAY = {
    INSUFFICIENT_EVIDENCE: ("Insufficient Evidence", "أدلة غير كافية"),
    NOT_ASSESSED: ("Not Assessed", "لم يتم التقييم"),
    LOW_CONFIDENCE: ("Evidence Not Conclusive", "أدلة غير حاسمة"),
}

EVIDENCE_LIMITS_HEADING = ("Not a Confirmed Gap – Insufficient Evidence", "ليست فجوة مؤكدة – أدلة غير كافية")

EVIDENCE_LIMITS_NOTE = (
    "The competencies below are required for this role, but this assessment did not provide enough "
    "reliable evidence to determine the candidate's level. They are not confirmed skills gaps, so no "
    "training is recommended at this stage.",
    "الكفاءات أدناه مطلوبة لهذه الوظيفة، لكن هذا التقييم لم يوفر أدلة موثوقة كافية لتحديد مستوى المرشح "
    "فيها. وهي ليست فجوات مهارية مؤكدة، لذلك لا يُوصى بتدريب بشأنها في هذه المرحلة.",
)

# Spec section 8.
PLAN_NOTE = (
    "These recommendations are based only on the results of this assessment. They do not mean that "
    "any training has been completed or that the candidate's skills have changed. Any improvement "
    "can only be confirmed through a new assessment after training.",
    "تستند هذه التوصيات فقط إلى نتائج هذا التقييم، ولا تعني أن أي تدريب قد أُنجز أو أن مهارات المرشح "
    "قد تغيّرت. ولا يمكن تأكيد أي تحسّن إلا من خلال تقييم جديد بعد التدريب.",
)

STATUS_DISPLAY = ("Recommended – Not Yet Completed", "موصى به – لم يُنفَّذ بعد")

# Spec section 9.
CARE_NOTICE = (
    "These recommendations identify suggested development areas only. They do not constitute a "
    "medical qualification, professional licence, or authorization to perform regulated healthcare "
    "tasks. Any healthcare-related duties must follow applicable regulations, care plans and "
    "instructions from qualified professionals.",
    "تحدد هذه التوصيات مجالات تطوير مقترحة فقط، ولا تُعد مؤهلاً طبياً أو ترخيصاً مهنياً أو تصريحاً "
    "بممارسة مهام الرعاية الصحية الخاضعة للتنظيم. ويجب أن تخضع أي مهام متعلقة بالرعاية الصحية للأنظمة "
    "المعمول بها وخطط الرعاية وتعليمات المختصين المؤهلين.",
)


def _pick(pair, language):
    return pair[1] if language == "ar" else pair[0]


def dimension_for_risk_key(risk_key):
    return RISK_KEY_TO_DIMENSION.get(risk_key)


def role_group(role_code):
    return ROLE_GROUPS.get((role_code or "").strip().lower())


def _role_wording(by_role, by_group, default, dimension, role_code):
    role = (role_code or "").strip().lower()
    return (
        (by_role.get(role) or {}).get(dimension)
        or (by_group.get(role_group(role_code)) or {}).get(dimension)
        or default.get(dimension)
    )


def training_area(dimension, role_code, language="en"):
    pair = _role_wording(ROLE_TRAINING_AREAS, ROLE_GROUP_TRAINING_AREAS, DEFAULT_TRAINING_AREAS, dimension, role_code)
    return _pick(pair, language) if pair else ""


def training_focus(dimension, role_code, language="en"):
    pair = _role_wording(ROLE_TRAINING_FOCUS, ROLE_GROUP_TRAINING_FOCUS, DEFAULT_TRAINING_FOCUS, dimension, role_code)
    return _pick(pair, language) if pair else ""


def training_focus_display(dimension, role_code, language="en"):
    """The training focus as a stand-alone line ("Training Focus: ..."),
    without the leading article it carries inside the "Why This Training?"
    sentence."""
    focus = training_focus(dimension, role_code, language)
    if language != "ar" and focus.startswith("the "):
        focus = focus[4:]
    return focus[:1].upper() + focus[1:] if focus and language != "ar" else focus


def plan_note(language="en"):
    return _pick(PLAN_NOTE, language)


def care_notice(role_code, language="en"):
    """Spec section 9 safeguard - only for care and healthcare role groups."""
    return _pick(CARE_NOTICE, language) if role_group(role_code) in CARE_ROLE_GROUPS else ""


def risk_level_display(level, language="en"):
    return _pick(RISK_LEVEL_DISPLAY.get(level, (level, level)), language)


_LEVEL_RANK = {"Low": 1, "Medium": 2, "High": 3}
_RAISED_CAUSE = {
    "critical": ("a recorded critical failure", "إخفاق حرج مسجَّل"),
    "zero_scored": ("a Critical answer that scored 0", "إجابة حرجة حصلت على صفر"),
    "safety_concern": ("a possible safety concern in an answer", "ملاحظة سلامة محتملة في إجابة"),
    "critical_competency": ("a confirmed gap in a Critical competency of this role", "فجوة مؤكدة في كفاءة حرجة لهذا الدور"),
}


def explain_raised_risk_level(card, *, score_level, language="en"):
    """Full-system review GC-02 (Dec 2026): a card could read "Risk Level:
    High" beside a low Risk Indicator Score such as 17/100, because a
    critical failure (or a Critical-competency gap) raises the level above
    what the score alone gives. When that happens the level states why:
    "High (raised from Low by a recorded critical failure)". `score_level`
    is the level the competency's score alone gives. Nothing is re-scored."""
    level = card.get("risk_level")
    if level not in _LEVEL_RANK or score_level not in _LEVEL_RANK:
        return card
    if _LEVEL_RANK[level] <= _LEVEL_RANK[score_level]:
        return card
    if card.get("critical"):
        cause = "critical"
    elif card.get("safety_concern"):
        cause = "safety_concern"
    elif card.get("zero_scored_critical"):
        cause = "zero_scored"
    else:
        cause = "critical_competency"
    reason = _pick(_RAISED_CAUSE[cause], language)
    shown = risk_level_display(level, language)
    lower = risk_level_display(score_level, language)
    card["risk_level_reason"] = reason
    card["risk_level_display"] = (
        f"{shown} (رُفع من {lower} بسبب {reason})" if language == "ar"
        else f"{shown} (raised from {lower} by {reason})"
    )
    return card


def training_priority(*, critical, risk_level):
    """Training Priority for a confirmed competency gap - always High,
    Medium or Low, never blank. A recorded critical failure is High; any
    other gap takes the competency's existing Risk Indicator level; a gap
    whose risk level was not recorded (older reports) is Medium. Derived
    from the existing assessment output only - nothing is re-scored."""
    if critical:
        return "High"
    return risk_level if risk_level in PRIORITY_DISPLAY else "Medium"


def priority_display(priority, language="en"):
    return _pick(PRIORITY_DISPLAY.get(priority, (priority, priority)), language)


def gap_statement(competency, *, critical=False, zero_scored=False, language="en", safety_concern=False):
    """Spec section 3 - standard or critical wording, chosen by the existing
    assessment output (a recorded critical failure), never by a new rule.
    `zero_scored`: OUT-07 (8 Dec 2026) - an answer in a Critical competency
    scored 0 while the competency itself met its pass mark."""
    if critical:
        return (
            f"{competency}: لم يُستوفَ متطلب أساسي في هذا التقييم."
            if language == "ar"
            else f"{competency}: A critical requirement was not met in this assessment."
        )
    if safety_concern:
        # Manager decision, 16 Dec 2026 (Option B).
        return (
            f"{competency}: رُصدت ملاحظة سلامة محتملة في إحدى إجابات المرشح في هذه الكفاءة."
            if language == "ar"
            else f"{competency}: A possible safety concern was noted in one of the candidate's answers in this competency."
        )
    if zero_scored:
        # 17 Dec 2026: an answer can score 0 under its approved rule while
        # showing some points, so the statement no longer says "none".
        return (
            f"{competency}: حصلت إحدى إجابات المرشح في هذه الكفاءة الحرجة على درجة 0 وفق قاعدة الاحتساب المعتمدة."
            if language == "ar"
            else f"{competency}: One of the candidate's answers in this Critical competency scored 0 under the approved scoring rule."
        )
    return (
        f"{competency}: جاءت نتيجة تقييم المرشح دون المستوى المتوقع لهذه الوظيفة."
        if language == "ar"
        else f"{competency}: The candidate's assessment result was below the level expected for this role."
    )


def why_this_training(gap_detail, dimension, role_code, language="en"):
    """Spec section 5 template. `gap_detail` states what the recorded
    evidence shows was not demonstrated - built by the caller from the
    assessment record only."""
    focus = training_focus(dimension, role_code, language)
    if language == "ar":
        return (
            f"تهدف هذه التوصية إلى معالجة الفجوة المحددة، وهي: {gap_detail}. "
            f"ويركز التدريب المقترح على {focus} المطلوبة لهذه الوظيفة."
        )
    return (
        f"This recommendation addresses the identified gap: {gap_detail}. "
        f"The recommended training focuses on {focus} required for this role."
    )


def reassessment_text(competency, language="en"):
    return (
        f"إعادة تقييم {competency} بعد إتمام التدريب الموصى به لقياس أي تحسّن فعلي."
        if language == "ar"
        else f"Reassess {competency} after the recommended training is completed, to measure any actual improvement."
    )


def _norm_point(text):
    return re.sub(r"[^\w]+", " ", str(text or "").lower(), flags=re.UNICODE).strip()


def build_targeted_training(
    *, question_order, question_code, task_text, approved_points, approved_points_en=None, missing_points_en=(),
    critical_failure=False, scored_zero=False, score_display="", priority="", language="en", critical_points=(),
    matched_any=None, credit_points_missing=(),
):
    """Gap-to-training alignment (management review, 12 Dec 2026): the
    training for one answer that fell short, built from that question's own
    approved bank content - the task the candidate was asked and its
    approved procedure points (Must Include). Nothing generic and nothing
    invented: the points are the bank's, in the report language, and the
    ones the answer did not demonstrate are marked from the scoring record.

    `approved_points_en` are the English points in the same order as
    `approved_points` (bank order); they let the English `missing_points_en`
    recorded by the scoring engine be matched to the report-language points.

    Manager review of the AI-Led sample reports, 17 Dec 2026: an answer that
    scored 0 but showed some approved points (`matched_any`) is not "none
    demonstrated". Its points are marked from the scoring record like any
    other answer, and the outcome says which points the approved rule needs
    before any credit (`credit_points_missing`: groups of 1-based bank
    positions with their English points), so the card agrees with the
    Evidence Summary and the recorded score. The score is never changed.
    """
    ar = language == "ar"
    def tidy(point):
        point = str(point).strip().rstrip(".;،؛ ").strip()
        return point[:1].upper() + point[1:] if point and not ar else point

    points = [tidy(p) for p in (approved_points or []) if tidy(p)]
    en_points = [str(p).strip() for p in (approved_points_en or points) if str(p).strip()]
    missing = {_norm_point(m) for m in (missing_points_en or ()) if _norm_point(m)}
    # The scoring record names missed points in English (bank order). They
    # map onto report-language points one to one only when both lists have
    # the same number of points; otherwise no point is marked (None) rather
    # than guessed. A zero-scored answer with no point matched demonstrated
    # none of them.
    mappable = len(en_points) == len(points)
    if matched_any is None:
        matched_any = bool(points and missing) and mappable and any(_norm_point(p) not in missing for p in en_points)
    partial_zero = bool(scored_zero and matched_any and not critical_failure)
    covers = []
    for index, point in enumerate(points):
        if scored_zero and not partial_zero:
            demonstrated = False
        elif mappable:
            demonstrated = _norm_point(en_points[index]) not in missing
        else:
            demonstrated = None
        covers.append({"point": point, "demonstrated": demonstrated})
    not_demonstrated = [item["point"] for item in covers if item["demonstrated"] is False]
    shown = sum(1 for item in covers if item["demonstrated"] is True)
    # The points the approved rule needs before any credit, in the report
    # language (bank position when mappable; the English point otherwise,
    # never in an Arabic report).
    credit = []
    for group in credit_points_missing or ():
        names = []
        for position, english in zip(group.get("ordinals") or [], group.get("points") or []):
            if mappable and 0 < position <= len(points):
                names.append(points[position - 1])
            elif not ar:
                names.append(tidy(english))
        if names:
            credit.append(names)
    task = (task_text or "").strip()
    # Inside the title the question's own closing full stop is dropped, so
    # the sentence does not end in ".”." (question marks are kept).
    quoted = task[:-1] if task.endswith(".") else task
    hits = [str(h).strip() for h in (critical_points or ()) if str(h).strip()]
    if ar:
        title = (f"تدريب موجَّه على مهمة السؤال {question_order}: «{quoted}»" if task
                 else f"تدريب موجَّه على مهمة السؤال {question_order}")
        if not points:
            summary = f"{title}."
        else:
            summary = f"{title}. يغطي التدريب الإجراء المعتمد: {'؛ '.join(points)}."
        if partial_zero:
            outcome = (f"تضمّنت الإجابة {shown} من أصل {len(points)} من خطوات الإجراء المعتمد." if shown
                       else "تضمّنت الإجابة بعض خطوات الإجراء المعتمد.")
            if not_demonstrated:
                outcome += f" لم تُظهر الإجابة: {'؛ '.join(not_demonstrated)}."
            if credit:
                needed = "؛ ".join(" أو ".join(names) for names in credit)
                outcome += f" وفق قاعدة الاحتساب المعتمدة لا تُمنح الإجابة أي درجة ما لم تتضمن: {needed}، لذلك كانت درجتها 0."
            else:
                outcome += " ولم تبلغ الإجابة الحد الأدنى المطلوب وفق قاعدة الاحتساب المعتمدة، لذلك كانت درجتها 0."
        elif scored_zero:
            outcome = "لم تتضمن الإجابة أيًّا من خطوات الإجراء المعتمد."
        elif critical_failure:
            outcome = (f"تضمّنت الإجابة نقطة إخفاق حرجة: {'؛ '.join(hits)}." if hits
                       else "تضمّنت الإجابة نقطة إخفاق حرجة.")
        elif not_demonstrated:
            outcome = f"لم تُظهر الإجابة: {'؛ '.join(not_demonstrated)}."
        elif missing:
            outcome = "لم تُظهر الإجابة بعض نقاط الإجراء المعتمد (انظر دليل التقييم أعلاه)."
        else:
            outcome = "لم تستوفِ الإجابة المستوى المتوقع."
    else:
        title = (f"Targeted training on the task in Question {question_order}: \u201c{quoted}\u201d" if task
                 else f"Targeted training on the task in Question {question_order}")
        if not points:
            summary = f"{title}."
        else:
            summary = f"{title}. The training covers the approved procedure: {'; '.join(points)}."
        if partial_zero:
            outcome = (f"The answer included {shown} of {len(points)} approved procedure steps." if shown
                       else "The answer included some of the approved procedure steps.")
            if not_demonstrated:
                outcome += f" Not demonstrated in the answer: {'; '.join(not_demonstrated)}."
            if credit:
                needed = " and ".join(" or ".join(f"“{n}”" for n in names) for names in credit)
                outcome += (f" Under the approved scoring rule an answer earns credit only if it includes {needed}, "
                            "so it scored 0.")
            else:
                outcome += " Under the approved scoring rule this is below the minimum for credit, so it scored 0."
        elif scored_zero:
            outcome = "The answer included none of the approved procedure steps."
        elif critical_failure:
            outcome = (f"The answer included a critical failure point: {'; '.join(hits)}." if hits
                       else "The answer included a critical failure point.")
        elif not_demonstrated:
            outcome = f"Not demonstrated in the answer: {'; '.join(not_demonstrated)}."
        elif missing:
            outcome = "Some approved procedure points were not demonstrated (see the evidence above)."
        else:
            outcome = "The answer did not reach the expected level."
    return {
        "question_order": question_order,
        "question_code": question_code or "",
        "task": task,
        "title": title,
        "summary": summary,
        "covers": covers,
        "not_demonstrated": not_demonstrated,
        "outcome": outcome,
        "score_display": score_display or "",
        "critical_failure": bool(critical_failure),
        "scored_zero": bool(scored_zero),
        "priority": priority,
        "priority_display": priority_display(priority, language) if priority else "",
    }


def targeted_rationale(targeted, language="en"):
    """"Why This Training?" when the card carries targeted training: the
    question, what the answer did not show, and what the training covers."""
    ar = language == "ar"
    parts = []
    for item in targeted:
        if ar:
            task = item['task'][:-1] if item['task'].endswith(".") else item['task']
            label = f"السؤال {item['question_order']}" + (f" («{task}»)" if task else "")
            parts.append(
                f"{label}: {item['outcome']} "
                "يغطي التدريب الإجراء المعتمد لهذه المهمة تحديدًا."
            )
        else:
            task = item['task'][:-1] if item['task'].endswith(".") else item['task']
            label = f"Question {item['question_order']}" + (f" (\u201c{task}\u201d)" if task else "")
            parts.append(
                f"{label}: {item['outcome']} "
                "The training covers the approved procedure for this exact task."
            )
    lead = (
        "ترتبط هذه التوصية مباشرةً بالإجابات التي لم تستوفِ المطلوب في هذه الكفاءة. "
        if ar else
        "This recommendation is linked directly to the answers in this competency that fell short. "
    )
    return lead + " ".join(parts)


def build_plan_item(
    *, dimension, competency, priority, critical, result, risk_score_display, risk_level, evidence, gap_detail,
    role_code, language="en", zero_scored=False, targeted=None, safety_concern=False,
):
    """One confirmed competency gap card (spec section 2 field order).
    Every value comes from the existing assessment output: `result` is the
    competency result, `risk_score_display`/`risk_level` the existing Risk
    Indicator, `evidence` the recorded findings, `priority` the existing
    level. Management decision A1 (9 Dec 2026): every confirmed gap gets a
    card. When no approved training wording exists for the competency, no
    recommendation is invented: the card says so and asks a reviewer to
    assign one (status NO_APPROVED_TRAINING)."""
    general_area = training_area(dimension, role_code, language)
    area = general_area
    targeted = [item for item in (targeted or []) if item]
    status = "RECOMMENDED"
    if targeted:
        # Management review, 12 Dec 2026: the recommendation names the exact
        # task(s) that fell short and their approved procedure. The role's
        # competency-wide module is kept only as a broader, optional module.
        area = " ".join(item["summary"] for item in targeted)
    elif not area:
        status = "NO_APPROVED_TRAINING"
        area = (
            "لا يوجد تدريب معتمد مسجّل لهذه الكفاءة؛ يحدّده المراجع."
            if language == "ar"
            else "No approved training on file for this competency; a reviewer will assign it."
        )
    evidence = [line for line in (evidence or []) if line]
    # Every confirmed gap shows a High / Medium / Low Training Priority.
    # OUT-07: a zero-scored answer in a Critical competency is High.
    priority = training_priority(critical=critical or zero_scored or safety_concern, risk_level=priority)
    return {
        "dimension": dimension,
        "competency": competency,
        "critical": bool(critical),
        "zero_scored_critical": bool(zero_scored and not critical),
        "safety_concern": bool(safety_concern and not critical),
        "gap": gap_statement(competency, critical=critical, zero_scored=zero_scored, language=language,
                             safety_concern=safety_concern and not critical),
        "result": result or "",
        "risk_score_display": risk_score_display or "",
        "risk_level": risk_level or "",
        "risk_level_display": risk_level_display(risk_level, language) if risk_level else "",
        "evidence": evidence,
        # Single-string form kept for the PDF and older readers.
        "finding": " ".join(evidence),
        "priority": priority,
        "priority_display": priority_display(priority, language),
        "training_area": area,
        "training_focus": (
            ("الإجراء المعتمد للمهمة التي لم تُستوفَ في هذا التقييم" if language == "ar"
             else "The approved procedure for the task that fell short in this assessment")
            if targeted else training_focus_display(dimension, role_code, language)
        ),
        "recommended_action": area,
        "targeted_training": targeted,
        # The role's competency-wide module, shown as an optional broader
        # module beside targeted training (empty when there is none).
        "related_training_area": general_area if targeted else "",
        "rationale": (
            targeted_rationale(targeted, language) if targeted
            else why_this_training(gap_detail, dimension, role_code, language) if status == "RECOMMENDED"
            else (f"الفجوة المحددة: {gap_detail}." if language == "ar" else f"The identified gap: {gap_detail}.")
        ),
        "reassessment": reassessment_text(competency, language),
        "status": status,
        "status_display": (
            _pick(STATUS_DISPLAY, language) if status == "RECOMMENDED"
            else ("بانتظار تحديد التدريب" if language == "ar" else "Training to be assigned")
        ),
    }


def evidence_limits_heading(language="en"):
    return _pick(EVIDENCE_LIMITS_HEADING, language)


def evidence_limits_note(language="en"):
    return _pick(EVIDENCE_LIMITS_NOTE, language)


def build_evidence_limit_item(*, dimension, competency, status, language="en"):
    """Spec section 7 statuses A/B/C - reported as such, never as a gap."""
    ar = language == "ar"
    if status == LOW_CONFIDENCE:
        explanation = (
            f"لم تُظهر نتيجة {competency} فجوة مؤكدة، لكن تعذّر تفسير أجزاء من الإجابات بثقة كافية لتأكيد "
            "وجود فجوة أو نفيها."
            if ar
            else f"The {competency} result did not show a confirmed gap, but parts of the answers could not be "
            "interpreted with enough confidence to confirm or rule one out."
        )
        # Sample-report review, 15 Dec 2026: an information-only note, never
        # a pending human review on an automatic result (HR-01).
        next_step = (
            "احتُسبت هذه الإجابات على ما تُظهره بوضوح. تحقّق من هذه الكفاءة عند بدء العمل أو في إعادة "
            "التقييم قبل اتخاذ قرار بشأن التدريب."
            if ar
            else "These answers were scored on what they clearly show. Check this competency at onboarding or in a "
            "reassessment before deciding on training."
        )
    elif status == INSUFFICIENT_EVIDENCE:
        explanation = (
            f"لم يوفر هذا التقييم أدلة مكتملة كافية لتحديد مستوى المرشح في {competency}."
            if ar
            else f"This assessment did not provide enough completed evidence to determine the candidate's level in {competency}."
        )
        next_step = (
            f"استكمال تقييم {competency} قبل اتخاذ قرار بشأن الحاجة إلى التدريب."
            if ar
            else f"Complete the assessment of {competency} before deciding whether training is needed."
        )
    else:
        explanation = (
            f"لم يتم تقييم {competency} في هذا التقييم، مع أنها مطلوبة لهذه الوظيفة."
            if ar
            else f"{competency} was not assessed in this assessment, although it is required for this role."
        )
        next_step = (
            "استكمال تقييم هذه الكفاءة قبل اتخاذ قرار بشأن الحاجة إلى التدريب."
            if ar
            else "Complete the assessment of this competency before deciding whether training is needed."
        )
    return {
        "dimension": dimension,
        "competency": competency,
        "status": status,
        "status_display": _pick(EVIDENCE_LIMIT_STATUS_DISPLAY[status], language),
        "explanation": explanation,
        "next_step": next_step,
    }
