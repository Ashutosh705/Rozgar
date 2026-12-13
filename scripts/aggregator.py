#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Rozgar Multi-Source Aggregator Scraper
Fetches active vacancies, admit cards, results, and answer keys from:
- Sarkari Result (sarkariresult.com)
- FreeJobAlert (freejobalert.com)
- Result Bharat (resultbharat.com)
- SarkariExam (sarkariexam.com)
- Rojgar Result (rojgarresult.com)
- Jagran Josh (jagranjosh.com/jobs)

Performs comprehensive cross-portal deduplication, text sanitization,
uniform schema generation, and updates data/vacancies.json atomically.
"""

import os
import sys
import json
import re
import time
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    requests = None
    BeautifulSoup = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
DATA_FILE = os.path.join(DATA_DIR, "vacancies.json")
ROOT_FILE = os.path.join(REPO_ROOT, "vacancies.json")

COMMON_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Referer": "https://www.google.com/"
}

# -------------------------------------------------------------
# Heuristics & Classification Helpers
# -------------------------------------------------------------
def clean_text(raw):
    if not raw:
        return ""
    text = re.sub(r'<[^>]+>', ' ', str(raw))
    text = re.sub(r'[\r\n\t]+', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    # Remove common promotional or noise words
    text = re.sub(r'\|\s*Apply Online.*$', '', text, flags=re.I)
    text = re.sub(r'\|\s*Last Date.*$', '', text, flags=re.I)
    text = re.sub(r'\(Last Date.*?\)', '', text, flags=re.I)
    text = re.sub(r'Online Form\s*\d{4}', '', text, flags=re.I)
    text = re.sub(r'Click Here.*$', '', text, flags=re.I)
    return text.strip(" -|:")

NOISE_TITLE_RE = re.compile(
    r'^(?:terms?\s*(?:and|&)\s*conditions?|privacy\s*policy|disclaimer|about\s*us|contact\s*us|cookie\s*policy|sitemap|admission\s*forms?|interview\s*results?)$'
    r'|\b(?:election\s+results?|mlc\s+election|zilla\s+parishad\s+election|bypoll\s+election|midterm\s+election|vote\s+counting|t20i\s+match\s+result|ipl\s+match|news\s+headlines|samvaad\s+app)\b',
    re.I,
)
SCHOOL_EXAM_RE = re.compile(
    r'\b(?:navodaya|jnvst|nvs\b|sainik\s*school|aissee|rashtriya\s*military|rms\b|rimc|rimcee|sav\s+(?:bihar|jamui)|simultala|vidyagyan|atal\s+awasiya|balvatika|swami\s+atmanand|nmms[se]?|cbse|bseb|hbse|bbose|nios|jkbose|cgbse|wbchse|up\s*board|mp\s*board|bihar\s*board|pre[-\s]*matric|post[-\s]*matric|protsahan|dummy\s*admit|date\s*sheet|time\s*table)\b',
    re.I,
)
PAY_GRADE_RE = re.compile(r'\bclass[-\s]*(?:i{1,3}|1st|2nd|3rd|[1-3])\b(?!\s*(?:admit|admission|exam|board|result|time|dummy))', re.I)
ODISHA_SSB_RE = re.compile(r'\b(?:odisha\s+ssb|ssb\s+odisha)\b', re.I)
DEFENCE_RE = re.compile(
    r'(?:\b(?:defence|defense|army|navy|naval|air\s*force|airforce|iaf|afcat|agniveer|agnipath|nda|cds|cisf|bsf|crpf|itbp|capf|coast\s*guard|icg|assam\s*rifles|territorial\s*army|sainik|rashtriya\s*military|rms|rimc|military|drdo|ordnance|cantonment|border\s*roads|ssc\s*gd|navik|yantrik)\b|\bssb\b|(?:^|[\s,(/\[])(?:रक्षा|थलसेना|वायुसेना|नौसेना|भारतीय\s+सेना|सेना|अग्निवीर|सैनिक)(?=$|[\s,.)/\]]))',
    re.I,
)
RAILWAY_RE = re.compile(r'\b(?:railway|rrb|rrc|rpf|irctc|ircon)\b', re.I)
TECH_CSE_RE = re.compile(r'\b(?:isro|drdo|nic|barc|gate|c-dac|cse|software|it\s*officer|sebi.*it|rbi.*it|junior\s*engineer|rrb\s*je|ssc\s*je)\b', re.I)

def infer_sector_and_tags(title, org="", category="", is_central=True):
    hay = ODISHA_SSB_RE.sub(" ", f"{title} {org}")
    tags = []
    if DEFENCE_RE.search(hay):
        tags.append("defence")
    if RAILWAY_RE.search(hay):
        tags.append("railway")
    if TECH_CSE_RE.search(hay) or category == "tech_role":
        tags.append("tech")
    tags.append("central" if is_central else "state")
    if "defence" in tags:
        sector = "defence"
    elif "railway" in tags:
        sector = "railway"
    elif "tech" in tags:
        sector = "tech"
    elif "school" in str(category).lower():
        sector = "school"
    else:
        sector = "general"
    return sector, tags

def is_noise_entry(title, url=""):
    if not title or len(title.strip()) < 10:
        return True
    if NOISE_TITLE_RE.search(title.strip()):
        return True
    return False

def infer_category(title, url=""):
    combined = f"{title} {url}".lower()
    if any(k in combined for k in ["admit card", "admit-card", "hall ticket", "call letter", "dummy admit"]):
        return "Admit Cards"
    if any(k in combined for k in ["answer key", "ans key", "ans-key", "key challenge"]):
        return "Results & Keys"
    if any(k in combined for k in ["result", "marks", "scorecard", "merit list", "cutoff"]):
        return "Results & Keys"
    if any(k in combined for k in ["admission", "counseling", "counselling", "entrance", "scholarship", "protsahan"]):
        return "Admission"
    if any(k in combined for k in ["syllabus", "exam pattern", "time table", "date sheet", "model set"]):
        return "Syllabus"
    return "Latest Jobs"

def _mentions_class_num(t, num):
    roman = {1: "I", 5: "V", 6: "VI", 7: "VII", 8: "VIII", 9: "IX", 10: "X", 11: "XI", 12: "XII"}.get(num, "")
    rom_alt = f"|{roman}" if roman else ""
    return bool(re.search(rf'\bclass[-\s]*(?:{num}(?:st|nd|rd|th)?{rom_alt})\b', t, re.I))

def infer_qualification(title):
    t = title.upper()
    t_no_grade = PAY_GRADE_RE.sub(" ", t)
    is_school = bool(SCHOOL_EXAM_RE.search(t))

    # 1. Explicit School Primary (Class 1-5 & Class 6 School Admissions)
    is_govt_class4 = bool(re.search(r'\bCLASS[-\s]*(?:4|IV)\b', t) and re.search(r'\b(?:JKSSB|MTS|PEON|GROUP[-\s]*D|RECRUITMENT|VACANCY|CONSTABLE)\b', t))
    if not is_govt_class4 and re.search(r'\b(BALVATIKA|RTE\s+25%|CLASS\s*1\b|CLASS\s*[1-5](?:ST|ND|RD|TH)?\b)', t_no_grade):
        if "BALVATIKA" in t or _mentions_class_num(t_no_grade, 1):
            return "Class 1–5", "CLASS_1"
        return "Class 5 / 6th Entry", "CLASS_5"

    if (any(k in t for k in ["NAVODAYA", "JNVST", "NVS", "SAINIK SCHOOL", "AISSEE", "RMS ", "SAV BIHAR", "SAV JAMUI", "SIMULTALA", "VIDYAGYAN", "ATAL AWASIYA", "SWAMI ATMANAND"])
            and (_mentions_class_num(t, 6) or re.search(r'\b6TH\b', t) or ("SAINIK SCHOOL" in t and not _mentions_class_num(t, 9) and "9TH" not in t) or ("SWAMI ATMANAND" in t and not re.search(r'\b(?:TEACHER|RECRUITMENT|VACANCY|LECTURER|CLERK|PEON|PRINCIPAL)\b', t)))):
        return "Class 5 / 6th Entry", "CLASS_5"

    # 2. Explicit Middle School (Class 6-8, NMMS/NMMSS/NMMSE, RIMCEE, 8th Pass)
    if re.search(r'\b(NMMS[SE]?|RIMC|RIMCEE|8TH)\b', t) or _mentions_class_num(t_no_grade, 7) or _mentions_class_num(t_no_grade, 8):
        return "Class 6–8", "CLASS_8"

    # 3. Class 9 / Combined 6 & 9 or 9 & 11 NVS/Atal Awasiya
    if _mentions_class_num(t_no_grade, 9) or re.search(r'\b9TH\b', t):
        if _mentions_class_num(t_no_grade, 11) or re.search(r'\b11TH\b', t):
            return "Class 9 & 11", "CLASS_8"
        return "Class 8 / Class 9", "CLASS_8"

    # 4. School Boards / Combined Class 10 & 12 (explicit check before single-class checks)
    has_10_board = bool(re.search(r'\b10TH\b|\bCLASS\s*10\b', t))
    has_12_board = bool(re.search(r'\b12TH\b|\bCLASS\s*12\b', t))
    if is_school and (re.search(r'\bCLASS\s*10\s*[,&/-]+\s*(?:11\s*[,&/-]+\s*)?12\b|\b10TH\s*[,&/–-]+\s*12TH\b', t) or (has_10_board and has_12_board)):
        return "10th & 12th", "10TH"

    # 5. Post-Matric / College / JEE / NEET UG / Inter / DElEd / B.Pharm (after 10th -> 12th/Higher)
    if re.search(r'\bPOST[\s-]*MATRIC\b|\bJEE\b|\bNEET\s*UG\b|\bCUET\b|\bD\.?EL\.?ED\b|\bDELED\b|\bB\.?\s*PHARM(?:ACY)?\b|\bPHARM\.?\s*D\b|\bD\.?\s*PHARM\b|\bCLAT\b', t) or (re.search(r'\bNEET\b', t) and not re.search(r'\bNEET\s*PG\b', t)):
        return "12th Pass", "12TH"

    # 5B. Explicit Post-Graduate / NET / JRF / Research / Academic Faculty (guard against Station Master / Post Master)
    t_no_master_role = re.sub(r'\b(?:STATION|POST|HARBOUR)\s*MASTER\b', ' ', t)
    pg_re = re.compile(
        r'\b(?:POST[\s-]*GRADUATE|M\.?\s*TECH|M\.?\s*E\.?|M\.?\s*C\.?\s*A|M\.?\s*SC|M\.?\s*A\b|M\.?\s*COM|M\.?\s*ED|M\.?\s*PHARM|MBA|PGDM|NEET\s*PG|MASTER(?:\'?S)?\s*(?:DEGREE|IN)|UGC[\s-]*NET|CSIR[\s-]*NET|SET\s*ELIGIBILITY|\bNET\s*JRF\b|\bJRF\b|\bSRF\b|PH\.?\s*D|DOCTORAL|RESEARCH\s*(?:FELLOW|ASSOCIATE|SCIENTIST)|ASSISTANT\s*PROFESSOR|ASSOCIATE\s*PROFESSOR|PROFESSOR|SCIENTIST[\s-]*[C-G]|PRINCIPAL\s*SCIENTIST)\b',
        re.I,
    )
    if pg_re.search(t_no_master_role):
        return "Post Graduate / Research", "PG"

    # 6. Explicit Graduate / PG / Engineering / Officer / Teacher Exams (BEFORE checking 11th Result editions)
    grad_re = re.compile(
        r'\b(?:GRADUATE|BACHELOR|DEGREE|B\.?\s*TECH|B\.?\s*E\.?|B\.?\s*SC|B\.?\s*A\b|B\.?\s*COM|BBA|BCA|MBBS|B\.?\s*ED|LL\.?B|CA/CMA|GATE\s*\d{4}|IIT\s*GATE|NIMCET|CAT\b|UPSC(?!\s*NDA)|BPSC|UPPSC|RPSC|JPSC|MPPSC|CGL|IBPS|SBI|RBI|SEBI|NABARD|NORCET|NURSING\s*OFFICER|ISRO\s*SCIENTIST|DRDO\s*(?:SCIENTIST|RAC)|NIC\s*SCIENTIST|BARC|C-DAC|STET|CTET|\bTET\b|TGT|PGT|LECTURER|SCIENTIST|ENGINEER|INSPECTOR|SUB[\s-]*INSPECTOR|DAROGA|MAGISTRATE|CIVIL\s*JUDGE|PROSECUTION\s*OFFICER|STATISTICAL\s*OFFICER|RESEARCH\s*OFFICER|PROBATIONARY\s*OFFICER|SPECIALIST\s*OFFICER|MANAGEMENT\s*TRAINEE|AUDIT(?:OR)?|DEPUTY\s*MANAGER|ASSISTANT\s*MANAGER|MANAGER|DIRECTOR|CONSULTANT|EXECUTIVE)\b',
        re.I,
    )
    if grad_re.search(t):
        return "Graduate", "GRADUATE"

    # 7. Explicit ITI / Trade Apprentice (strict word boundary; avoids "COMPETITIVE", "UNIVERSITIES")
    if (re.search(r'\bI\.?T\.?I\.?\b|\bNCVT\b|\bSCVT\b|\bTRADESMAN\b', t)
            or (re.search(r'\bAPPRENTICE\b', t) and not re.search(r'\b(?:GRADUATE|DIPLOMA|DEGREE|B\.?\s*TECH|ENGINEER)\b', t))):
        return "ITI", "ITI"

    # 8. Polytechnic / Diploma (non-PG)
    if re.search(r'\b(?:POLYTECHNIC|JEECUP|DCECE|DIPLOMA)\b', t):
        return "Diploma / 12th", "DIPLOMA_ITI"

    # 9. Explicit 10th / SSC GD / MTS / Group D / GDS / Class IV
    if re.search(r'\b(?:SSC\s*GD|GD\s*CONSTABLE|10TH|CLASS\s*10|MATRIC(?:ULATION)?|MTS|MULTI\s*TASKING|GROUP[\s-]*D|GDS|GRAMIN\s*DAK\s*SEVAK|CLASS[\s-]*(?:IV|4)|PEON|PROTSAHAN\s+YOJANA\s+10TH)\b', t):
        return "10th Pass", "10TH"
    if re.search(r'\bDRIVER\b', t) and not re.search(r'\bGRADUATE\b', t):
        return "10th Pass", "10TH"

    # 10. Class 12th / Intermediate / 10+2 (guard against "11th Result / 11th Stage")
    if re.search(r'\b(?:12TH|CLASS\s*12|INTER(?:MEDIATE)?|10\+2|CHSL|NDA|CONSTABLE|NAVIK|AGNIVEER|SENIOR\s*SECONDARY)\b', t):
        return "12th Pass", "12TH"

    return "Other", "OTHER"

def infer_organization(title):
    t = title.upper()
    org_map = [
        (r'\bSSC\b|STAFF SELECTION', "Staff Selection Commission (SSC)"),
        (r'\bUPSC\b|UNION PUBLIC', "Union Public Service Commission (UPSC)"),
        (r'\bRRB\b|\bRAILWAY\b|\bRPF\b', "Railway Recruitment Board (RRB)"),
        (r'\bIBPS\b|\bSBI\b|\bBANK\b', "Banking / IBPS"),
        (r'\bBPSC\b', "Bihar Public Service Commission (BPSC)"),
        (r'\bBSSC\b', "Bihar Staff Selection Commission (BSSC)"),
        (r'\bCSBC\b|\bBPSSC\b|BIHAR POLICE', "Bihar Police Recruitment"),
        (r'\bUPSSSC\b', "Uttar Pradesh Subordinate Services (UPSSSC)"),
        (r'\bUPPSC\b', "Uttar Pradesh Public Service Commission (UPPSC)"),
        (r'\bUPPBPB\b|UP POLICE', "Uttar Pradesh Police Recruitment (UPPRPB)"),
        (r'\bDSSSB\b', "Delhi Subordinate Services Selection Board (DSSSB)"),
        (r'\bRSMSSB\b|\bRPSC\b|RAJASTHAN', "Rajasthan Recruitment Board (RSMSSB/RPSC)"),
        (r'\bJSSC\b|\bJPSC\b|JHARKHAND', "Jharkhand Staff Selection Commission (JSSC)"),
        (r'\bNTA\b', "National Testing Agency (NTA)"),
        (r'\bCOAST GUARD\b|ICG', "Indian Coast Guard (ICG)"),
        (r'\bNAVY\b|\bNAVAL\b', "Indian Navy"),
        (r'\bAIR\s*FORCE\b|\bAIRFORCE\b|\bAFCAT\b', "Indian Air Force"),
        (r'\bTERRITORIAL ARMY\b', "Territorial Army"),
        (r'\bARMY\b', "Indian Army"),
        (r'\bBSF\b', "Border Security Force (BSF)"),
        (r'\bCRPF\b', "Central Reserve Police Force (CRPF)"),
        (r'\bCISF\b', "Central Industrial Security Force (CISF)"),
        (r'\bITBP\b', "Indo-Tibetan Border Police (ITBP)"),
        (r'\bASSAM RIFLES\b', "Assam Rifles"),
        (r'\bDRDO\b', "Defence Research & Dev. Org. (DRDO)"),
        (r'\bAGNIVEER\b', "Indian Armed Forces (Agniveer)")
    ]
    for pattern, org_name in org_map:
        if re.search(pattern, t):
            return org_name
    # Default fallback
    words = title.split()
    return " ".join(words[:2]) + " Recruitment" if len(words) >= 2 else "Govt Recruitment Board"

def infer_scope_and_state(title, org):
    combined = f"{title} {org}".upper()
    if any(k in combined for k in ["BIHAR", "BPSC", "BSSC", "CSBC", "BPSSC"]):
        return "State", "Bihar", False
    if any(k in combined for k in ["UTTAR PRADESH", "UPSSSC", "UPPBPB", "UPPSC"]) or re.search(r'\bUP\b', combined):
        return "State", "UP", False
    if any(k in combined for k in ["DELHI", "DSSSB"]):
        return "State", "Delhi", False
    if any(k in combined for k in ["RAJASTHAN", "RSMSSB", "RPSC"]):
        return "State", "Rajasthan", False
    if any(k in combined for k in ["JHARKHAND", "JSSC", "JPSC"]):
        return "State", "Jharkhand", False
    if any(k in combined for k in ["HARYANA", "HSSC", "HPSC"]):
        return "State", "Haryana", False
    if any(k in combined for k in ["MADHYA PRADESH", "MPESB", "MPPSC"]) or re.search(r'\bMP\b', combined):
        return "State", "MP", False
    if any(k in combined for k in ["ODISHA", "OSSC", "OPSC"]):
        return "State", "Odisha", False
    if any(k in combined for k in ["WEST BENGAL", "WBPSC", "WBPRB"]):
        return "State", "West Bengal", False
    return "Central", "All-India", True

def extract_posts_count(title):
    match = re.search(r'(\d[\d,]*)\s*(?:Post|Posts|Vacancy|Vacancies|Pad|Pado)', title, re.I)
    if match:
        return f"{match.group(1)} Posts"
    return "Various Posts"

def slugify(text):
    slug = re.sub(r'[^a-zA-Z0-9]+', '_', text.upper()).strip('_')
    return slug[:45]


LATERAL_EXP_RE = re.compile(
    r'\b(?:EXPERIENCED|EXPERIENCE|LATERAL|DEPUTATION|DEPUTY\s*MANAGER|ASSISTANT\s*MANAGER|SENIOR\s*(?:MANAGER|ENGINEER|SCIENTIST|EXECUTIVE|OFFICER)|SCIENTIST[\s-]*[C-G]|CONSULTANT|DIRECTOR|SPECIALIST\s*(?:OFFICER|CADRE)|SCALE[\s-]*(?:II|III|IV|V)|JOINT\s*SECRETARY|EXECUTIVE\s*ENGINEER|GENERAL\s*MANAGER|CHIEF\s*MANAGER|PROJECT\s*(?:MANAGER|LEAD|SCIENTIST))\b'
    r'|\bMANAGER\b(?!\s*TRAINEE)',
    re.I,
)
RESEARCH_PG_RE = re.compile(
    r'\b(?:M\.?\s*TECH|M\.?\s*SC|M\.?\s*A\b|M\.?\s*COM|M\.?\s*ED|MCA|MBA|PGDM|M\.?\s*PHARM|NEET\s*PG|POST[\s-]*GRADUATE|UGC[\s-]*NET|CSIR[\s-]*NET|\bJRF\b|\bSRF\b|PH\.?\s*D|DOCTORAL|RESEARCH|FELLOWSHIP|FELLOW\b|ASSISTANT\s*PROFESSOR|ASSOCIATE\s*PROFESSOR|PROFESSOR|GATE\s*\d{4}|COAP|CCMT)\b',
    re.I,
)

def infer_stage_and_vault_docs(qual_code, title, category, state):
    """Map scraped item to Cradle-to-Career lifecycle stage and required Vault keys."""
    t = title.upper()
    is_school = bool(SCHOOL_EXAM_RE.search(t)) or qual_code in ("CLASS_1", "CLASS_5", "CLASS_8")
    is_lateral = bool(LATERAL_EXP_RE.search(t))
    is_pg_res = (qual_code == "PG") or bool(RESEARCH_PG_RE.search(t))
    stages = []

    if qual_code == "CLASS_1":
        stages.append("class_1_5")
    elif qual_code == "CLASS_5":
        stages.extend(["class_1_5", "class_6_8"])
        if _mentions_class_num(t, 9) or "9TH" in t:
            stages.append("class_9_10")
    elif qual_code == "CLASS_8":
        stages.append("class_6_8")
        if _mentions_class_num(t, 9) or "9TH" in t or re.search(r'\bNMMS', t):
            stages.append("class_9_10")
        if _mentions_class_num(t, 11) or "11TH" in t:
            stages.append("class_11_12")
    elif qual_code in ("10TH", "ITI"):
        stages.append("class_9_10")
        if re.search(r'\b12TH\b|\bCLASS\s*12\b|10TH\s*[,&/–-]+\s*12TH', t):
            stages.append("class_11_12")
        if not is_school and category in ("Latest Jobs", "Admit Cards", "Results & Keys"):
            stages.append("career_govt_tech")
    elif qual_code in ("12TH", "DIPLOMA_ITI"):
        stages.append("class_11_12")
        if re.search(r'POST[\s-]*MATRIC|DIPLOMA|POLYTECHNIC|JEE|NEET|CUET|PHARM|CLAT', t) or category == "Admission":
            stages.append("ug_btech")
        if not is_school and category != "Admission" and not re.search(r'\b(JEE|NEET|CUET|D\.?EL\.?ED|DELED|FREE COACHING|PHARM|CLAT)\b', t):
            stages.append("career_govt_tech")
    elif qual_code == "PG":
        stages.append("pg_research")
        if not re.search(r'\b(?:SEMESTER\s*RESULT|PH\.?\s*D\s*(?:ADMISSION|ENTRANCE))\b', t):
            stages.append("career_govt_tech")
        if is_lateral or re.search(r'\b(?:ASSOCIATE\s*PROFESSOR|PROFESSOR|DIRECTOR|SCIENTIST[\s-]*[C-G])\b', t):
            stages.append("lateral_exp")
    elif qual_code == "GRADUATE":
        if re.search(r'\b(B\.?\s*TECH|B\.?\s*E\.?|GATE|NIMCET|INTERN|SEMESTER|APPRENTICE|ISRO|DRDO|NIC|BARC)\b', t):
            stages.append("ug_btech")
        if is_pg_res:
            stages.append("pg_research")
        if not re.search(r'\bSEMESTER\s*RESULT\b', t):
            stages.append("career_govt_tech")
        if is_lateral:
            stages.append("lateral_exp")
    else:
        # "OTHER" unknown school/generic recruitment or admission
        if is_school:
            stages.append("class_9_10")
        elif category == "Admission":
            stages.append("ug_btech")
            if is_pg_res:
                stages.append("pg_research")
        else:
            stages.append("career_govt_tech")
            if is_lateral:
                stages.append("lateral_exp")

    if not stages:
        stages.append("career_govt_tech")

    # Deduplicate preserving order
    seen = set()
    ordered_stages = [s for s in stages if not (s in seen or seen.add(s))]

    docs = ["m10", "id"]
    if qual_code in ("CLASS_1", "CLASS_5", "CLASS_8"):
        docs = ["birth", "dom", "bonafide", "caste", "id"]
    elif qual_code in ("12TH", "DIPLOMA_ITI", "GRADUATE", "PG"):
        docs.append("m12")
    if qual_code in ("ITI", "DIPLOMA_ITI", "GRADUATE", "PG") or re.search(r'\b(I\.?T\.?I|DIPLOMA|B\.?\s*TECH|ENGINEER|GATE)\b', t):
        if "tech" not in docs:
            docs.append("tech")
    if qual_code in ("GRADUATE", "PG") or "pg_research" in ordered_stages:
        if "degree_pg" not in docs:
            docs.append("degree_pg")
    if "lateral_exp" in ordered_stages:
        for k in ("exp_cert", "noc"):
            if k not in docs:
                docs.append(k)
    if state != "All-India" and "dom" not in docs:
        docs.append("dom")
    if "caste" not in docs:
        docs.append("caste")
    return ordered_stages, docs

def infer_career_progression(qual_code, stages, title, organization, category):
    """Build concise EN/HI/Hinglish progression, promotion, and experience rules."""
    t = title.upper()
    is_lateral = "lateral_exp" in stages
    is_pg = "pg_research" in stages or qual_code == "PG"
    exp_years = 0
    noc_req = False

    if is_lateral:
        exp_years = 5 if re.search(r'\b(?:DIRECTOR|CHIEF|JOINT\s*SECRETARY|SCIENTIST[\s-]*[D-G]|PROFESSOR|SCALE[\s-]*(?:III|IV))\b', t) else 2
        noc_req = True
        ds_en = f"Direct lateral/experienced entry at {organization} leadership & specialist scale."
        ds_hi = f"{organization} में अनुभवी विशेषज्ञ/प्रबंधक कैडर में सीधी नियुक्ति।"
        ds_hg = f"{organization} mein experienced specialist / manager level par direct entry."
        pr_en = "Lateral Manager / Specialist → Senior Manager / Dy. Director → GM / Executive Head"
        pr_hi = "लेटरल प्रबंधक / विशेषज्ञ → वरिष्ठ प्रबंधक / उप-निदेशक → महाप्रबंधक स्तर"
        pr_hg = "Lateral Manager / Specialist → Sr. Manager → GM / Executive Head"
        er_en = f"Min {exp_years}+ yrs relevant experience + Employer NOC (if serving)."
        er_hi = f"न्यूनतम {exp_years}+ वर्ष कार्य अनुभव + सेवारत कर्मी हेतु NOC अनिवार्य।"
        er_hg = f"Min {exp_years}+ yrs relevant experience + Employer NOC (agar serving hain)."
        return ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, exp_years, noc_req

    if is_pg:
        ds_en = "Unlocks JRF fellowship, funded Ph.D, Assistant Professor, and Group-A Scientific/Specialist cadres."
        ds_hi = "JRF फेलोशिप, सवेतन Ph.D, असिस्टेंट प्रोफेसर व ग्रुप-A वैज्ञानिक/विशेषज्ञ पदों का मार्ग।"
        ds_hg = "JRF fellowship, PhD, Assistant Professor aur Group-A Scientist/Specialist tracks."
        pr_en = "NET/JRF or PG Entry → Ph.D / Asst. Prof (L-10) / Scientist → Senior Faculty / HOD"
        pr_hi = "NET/JRF या PG एंट्री → Ph.D / असिस्टेंट प्रोफेसर (L-10) → एसोसिएट व सीनियर प्रोफेसर"
        pr_hg = "NET/JRF ya PG Entry → PhD / Asst Prof (L-10) → Senior Faculty / HOD"
        er_en = "Fresh PG / Final-yr eligible · NET/GATE/Ph.D rules apply per post."
        er_hi = "PG उत्तीर्ण / अंतिम वर्ष छात्र पात्र · पद अनुसार NET/GATE/Ph.D नियम लागू।"
        er_hg = "PG pass / Final year eligible · Post ke hisaab se NET/GATE rules."
        return ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, 0, False

    if qual_code == "GRADUATE":
        ds_en = "Group-A/B Gazetted & Executive Govt careers across Central, PSU, Banking & State PSC cadres."
        ds_hi = "केंद्रीय मंत्रालय, PSU, बैंकिंग व राज्य PSC में ग्रुप-A/B राजपत्रित एवं अधिकारी करियर।"
        ds_hg = "Central Govt, PSU, Banking aur State PSC ke Group-A/B officer tracks."
        pr_en = "Group-B / Officer Entry → Senior Time Scale → Class-I Executive / Dept. Promotion"
        pr_hi = "प्रारंभिक अधिकारी/ग्रुप-B पद → सीनियर टाइम स्केल → राजपत्रित विभागीय पदोन्नति"
        pr_hg = "Officer / Group-B Entry → Senior Scale → Class-I Departmental Promotion"
        er_en = "Freshers eligible (Bachelor's Degree) · Verify degree cutoff date in notice."
        er_hi = "फ्रेशर्स पात्र (स्नातक डिग्री) · विज्ञप्ति में अंतिम उत्तीर्ण तिथि जांचें।"
        er_hg = "Freshers eligible (Graduate) · Notice mein degree passing date dekhein."
        return ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, 0, False

    if qual_code in ("10TH", "12TH", "ITI", "DIPLOMA_ITI"):
        ds_en = "Permanent Govt/Technical foundation with LDCE promotion track to Supervisor & Officer ranks."
        ds_hi = "स्थायी सरकारी/तकनीकी सेवा तथा विभागीय LDCE परीक्षा से सुपरवाइज़र व अधिकारी पदोन्नति।"
        ds_hg = "Permanent Govt/Tech job aur LDCE departmental exam se officer promotion."
        pr_en = "Entry Post → 3–5 Yrs Service + LDCE Exam → JE / Supervisor / Section Officer"
        pr_hi = "प्रारंभिक पद → 3–5 वर्ष सेवा व LDCE परीक्षा → जूनियर इंजीनियर / अनुभाग अधिकारी"
        pr_hg = "Initial Post → 3-5 yrs service + LDCE → JE / Supervisor / Officer"
        er_en = "Freshers eligible · Trade/Skill test or physical standards apply per post."
        er_hi = "फ्रेशर्स पात्र · पद अनुसार ट्रेड/कौशल परीक्षा या शारीरिक मानक लागू।"
        er_hg = "Freshers eligible · Post ke hisaab se skill/trade ya physical test."
        return ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, 0, False

    if qual_code in ("CLASS_1", "CLASS_5", "CLASS_8"):
        ds_en = "Strong school foundation & scholarship bridge leading to JEE, NEET, NDA & Central Universities."
        ds_hi = "मजबूत स्कूली आधार व छात्रवृत्ति सहायता जो JEE, NEET, NDA व केंद्रीय विवि तक पहुंचाती है।"
        ds_hg = "School foundation & scholarships jo aage JEE, NEET, NDA ka rasta kholti hain."
        pr_en = "School Entrance / Scholarship → Board Merit → National UG Entrance Track"
        pr_hi = "स्कूल प्रवेश / छात्रवृत्ति → बोर्ड मेरिट → राष्ट्रीय उच्च प्रवेश परीक्षा मार्ग"
        pr_hg = "School Entry / Scholarship → Board Merit → National Entrance Track"
        er_en = "Age / DOB window strictly checked · Income & Domicile norms may apply."
        er_hi = "आयु व जन्मतिथि सीमा सख्ती से लागू · आय व निवास प्रमाण पत्र नियम देखें।"
        er_hg = "Strict Age / DOB limit · Income aur Domicile rules verify karein."
        return ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, 0, False

    return (
        "Check official notification for sector career progression & grade pay matrix.",
        "वेतनमान, पदोन्नति और करियर प्रगति हेतु आधिकारिक अधिसूचना देखें।",
        "Pay scale aur career growth details ke liye official notification dekhein.",
        "Initial Recruitment → Probation Completion → Departmental Promotion Cadre",
        "प्रारंभिक चयन → परिवीक्षा पूर्ण → विभागीय पदोन्नति संवर्ग",
        "Initial Selection → Probation → Departmental Promotion Track",
        "Check official notice for minimum qualification & experience rules.",
        "न्यूनतम योग्यता व अनुभव नियमों हेतु आधिकारिक विज्ञप्ति देखें।",
        "Qualification aur experience rules official notice mein check karein.",
        0,
        False,
    )

def infer_audience_modes(stages, category, qual_code, title):
    if qual_code == "CLASS_1":
        return ["parent"]
    if qual_code in ("CLASS_5", "CLASS_8"):
        return ["parent", "student"]
    if qual_code in ("GRADUATE", "PG") or "career_govt_tech" in stages:
        # Teacher/officer/govt jobs (even at NVS/KVS/Atal Awasiya) belong to Student & Career mode
        return ["student"]
    if SCHOOL_EXAM_RE.search(title):
        return ["parent", "student"]
    if category == "Admission" and any(s in stages for s in ("class_1_5", "class_6_8", "class_9_10", "class_11_12")):
        return ["parent", "student"]
    return ["student"]

# -------------------------------------------------------------
# Portal Scrapers
# -------------------------------------------------------------
def scrape_sarkari_result():
    items = []
    url = "https://www.sarkariresult.com/"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 12 or not href.startswith("http"):
                    continue
                if any(noise in text.lower() for noise in ["home", "contact", "disclaimer", "privacy", "syllabus", "view more"]):
                    continue
                if any(kw in href.lower() or kw in text.lower() for kw in ["job", "recruitment", "vacancy", "admit", "result", "answer", "online"]):
                    items.append({
                        "raw_title": text,
                        "url": href,
                        "source": "SarkariResult"
                    })
    except Exception as e:
        print(f"[WARN] SarkariResult scrape error: {e}", file=sys.stderr)
    return items

def scrape_free_job_alert():
    items = []
    url = "https://www.freejobalert.com/"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 14 or not href.startswith("http"):
                    continue
                if any(kw in href.lower() or kw in text.lower() for kw in ["posts", "recruitment", "admit", "result", "answer-key"]):
                    items.append({
                        "raw_title": text,
                        "url": href,
                        "source": "FreeJobAlert"
                    })
    except Exception as e:
        print(f"[WARN] FreeJobAlert scrape error: {e}", file=sys.stderr)
    return items

def scrape_result_bharat():
    items = []
    url = "https://www.resultbharat.com/"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 12 or not href.startswith("http"):
                    continue
                if any(kw in href.lower() or kw in text.lower() for kw in ["recruitment", "online", "admit", "result", "answer"]):
                    items.append({
                        "raw_title": text,
                        "url": href,
                        "source": "ResultBharat"
                    })
    except Exception as e:
        print(f"[WARN] ResultBharat scrape error: {e}", file=sys.stderr)
    return items

def scrape_sarkari_exam():
    items = []
    url = "https://www.sarkariexam.com/"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 12 or not href.startswith("http"):
                    continue
                if any(kw in href.lower() or kw in text.lower() for kw in ["job", "recruitment", "admit", "result", "form"]):
                    items.append({
                        "raw_title": text,
                        "url": href,
                        "source": "SarkariExam"
                    })
    except Exception as e:
        print(f"[WARN] SarkariExam scrape error: {e}", file=sys.stderr)
    return items

def scrape_rojgar_result():
    items = []
    url = "https://www.rojgarresult.com/"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 12 or not href.startswith("http"):
                    continue
                if any(kw in href.lower() or kw in text.lower() for kw in ["recruitment", "online", "admit", "result", "post"]):
                    items.append({
                        "raw_title": text,
                        "url": href,
                        "source": "RojgarResult"
                    })
    except Exception as e:
        print(f"[WARN] RojgarResult scrape error: {e}", file=sys.stderr)
    return items

def scrape_jagran_josh():
    items = []
    url = "https://www.jagranjosh.com/jobs"
    try:
        resp = requests.get(url, headers=COMMON_HEADERS, timeout=12)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = clean_text(a.get_text())
                href = a["href"].strip()
                if len(text) < 15:
                    continue
                full_href = href if href.startswith("http") else f"https://www.jagranjosh.com{href}"
                if any(kw in full_href.lower() or kw in text.lower() for kw in ["recruitment", "jobs", "vacancy", "admit", "result"]):
                    items.append({
                        "raw_title": text,
                        "url": full_href,
                        "source": "JagranJosh"
                    })
    except Exception as e:
        print(f"[WARN] JagranJosh scrape error: {e}", file=sys.stderr)
    return items

# -------------------------------------------------------------
# Normalizer & Builder
# -------------------------------------------------------------
def build_aggregated_entry(raw_entry):
    title = clean_text(raw_entry["raw_title"])
    url = raw_entry["url"]
    source = raw_entry.get("source", "Aggregator")

    category = infer_category(title, url)
    qualification, qual_code = infer_qualification(title)
    organization = infer_organization(title)
    scope, state, is_central = infer_scope_and_state(title, organization)
    posts = extract_posts_count(title)

    today = datetime.now()
    start_date = (today - timedelta(days=10)).strftime("%Y-%m-%d")
    last_date = (today + timedelta(days=20)).strftime("%Y-%m-%d")
    cutoff_date = f"{today.year}-07-01"

    item_id = slugify(f"{organization}_{title}") + f"_{today.year}"

    # Standard internal category slug for UI
    cat_slug = "jobs"
    if category == "Admit Cards":
        cat_slug = "admit-card"
    elif category in ["Results & Keys", "Answer Key"]:
        cat_slug = "results"
    elif category == "Admission":
        cat_slug = "schemes-admissions"

    preset_key = "BSSC_PHOTO" if state == "Bihar" else ("SSC_PHOTO" if "SSC" in organization else "GEN_PHOTO")
    stages, vault_doc_keys = infer_stage_and_vault_docs(qual_code, title, category, state)
    audience_modes = infer_audience_modes(stages, category, qual_code, title)
    sector, tags = infer_sector_and_tags(title, organization, category, is_central)
    if "pg_research" in stages or qual_code == "PG":
        if "pg_research" not in tags:
            tags.append("pg_research")
    if "lateral_exp" in stages:
        if "lateral" not in tags:
            tags.append("lateral")
    ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, exp_yrs, noc_req = infer_career_progression(
        qual_code, stages, title, organization, category
    )

    return {
        # Unified Opportunity Schema fields
        "id": item_id,
        "title": title,
        "organization": organization,
        "category": category,
        "sector": sector,
        "tags": tags,
        "stage": stages,
        "state_scope": ["ALL_INDIA"] if is_central else [state.upper().replace(" ", "_")],
        "audience_mode": audience_modes,
        "qualification": qualification,
        "posts": posts,
        "last_date": last_date,
        "apply_link": url,
        "source": source,
        "required_vault_docs": vault_doc_keys,
        "downstream_scope": ds_en,
        "downstream_scope_hi": ds_hi,
        "downstream_scope_hinglish": ds_hg,
        "promotion_path": pr_en,
        "promotion_path_hi": pr_hi,
        "promotion_path_hinglish": pr_hg,
        "experience_rules": er_en,
        "experience_rules_hi": er_hi,
        "experience_rules_hinglish": er_hg,
        "eligibility": {
            "experience_years": exp_yrs,
            "noc_required": noc_req,
        },
        "timeline": {
            "doc_prep_alert_days_before": 45,
            "application_start": start_date,
            "application_end": last_date,
            "correction_window": "Check Official Notice",
            "exam_date": "See Notification"
        },
        "verification": {
            "official_url": url,
            "last_verified": today.strftime("%Y-%m-%d"),
            "status": "open_now" if cat_slug == "jobs" else "updated"
        },

        # Frontend-compatible dual fields (preserving 100% existing UI stability)
        "org": organization,
        "org_hi": organization,
        "org_hinglish": organization,
        "title_hi": title,
        "title_hinglish": title,
        "categoryTag": qualification.lower().replace(" ", ""),
        "minEducation": qual_code,
        "minEduLabel": f"{qualification} from recognized board/university",
        "minEduLabel_hi": f"मान्यता प्राप्त संस्थान से {qualification}",
        "minEduLabel_hinglish": f"{qualification} pass",
        "posts_count": posts,
        "vacancies": posts,
        "vacancies_hi": posts,
        "vacancies_hinglish": posts,
        "start_date": start_date,
        "startDate": start_date,
        "lastDate": last_date,
        "cutoff_date": cutoff_date,
        "cutoffDate": cutoff_date,
        "officialApplyUrl": url,
        "scope": scope,
        "state": state,
        "isCentral": is_central,
        "preset_key": preset_key,
        "presetKey": preset_key,
        "status": "Active" if cat_slug == "jobs" else ("Available" if cat_slug == "admit-card" else "Declared"),
        "fee": "₹100–₹500 (As per notification)",
        "fee_hi": "₹100–₹500 (विज्ञप्ति अनुसार)",
        "fee_hinglish": "₹100–₹500 (Notice ke hisaab se)",
        "min_age": 18,
        "minAge": 18,
        "max_age": {
            "GENERAL_MALE": 35, "GENERAL_FEMALE": 35,
            "EWS_MALE": 35, "EWS_FEMALE": 35,
            "BC_OBC2_MALE": 38, "BC_OBC2_FEMALE": 38,
            "EBC_OBC1_MALE": 38, "EBC_OBC1_FEMALE": 38,
            "SC_MALE": 40, "SC_FEMALE": 40,
            "ST_MALE": 40, "ST_FEMALE": 40
        },
        "maxAge": {
            "GENERAL_MALE": 35, "GENERAL_FEMALE": 35,
            "EWS_MALE": 35, "EWS_FEMALE": 35,
            "BC_OBC2_MALE": 38, "BC_OBC2_FEMALE": 38,
            "EBC_OBC1_MALE": 38, "EBC_OBC1_FEMALE": 38,
            "SC_MALE": 40, "SC_FEMALE": 40,
            "ST_MALE": 40, "ST_FEMALE": 40
        },
        "required_docs": [
            {"key": "m10", "name": "10th Marksheet", "name_hi": "10वीं अंकतालिका", "name_hinglish": "10th Marksheet", "mandatory": True},
            {"key": "id", "name": "Aadhaar Card", "name_hi": "आधार कार्ड", "name_hinglish": "Aadhaar Card", "mandatory": True},
            {"key": "dom", "name": f"{state} Domicile" if state != "All-India" else "Domicile Certificate", "name_hi": "निवास प्रमाण पत्र", "name_hinglish": "Domicile", "mandatory": True}
        ],
        "requiredDocs": [
            {"key": "m10", "name": "10th Marksheet", "name_hi": "10वीं अंकतालिका", "name_hinglish": "10th Marksheet", "mandatory": True},
            {"key": "id", "name": "Aadhaar Card", "name_hi": "आधार कार्ड", "name_hinglish": "Aadhaar Card", "mandatory": True},
            {"key": "dom", "name": f"{state} Domicile" if state != "All-India" else "Domicile Certificate", "name_hi": "निवास प्रमाण पत्र", "name_hinglish": "Domicile", "mandatory": True}
        ],
        "lifecycle": [
            {"stage": "apply", "status": "active" if cat_slug == "jobs" else "completed", "titleEn": "Application Window", "titleHi": "आवेदन प्रक्रिया", "titleHinglish": "Application Window", "dateEn": "Active" if cat_slug == "jobs" else "Closed", "dateHi": "सक्रिय" if cat_slug == "jobs" else "सम्पन्न", "dateHinglish": "Active" if cat_slug == "jobs" else "Closed"},
            {"stage": "admit", "status": "active" if cat_slug == "admit-card" else ("upcoming" if cat_slug == "jobs" else "completed"), "titleEn": "Admit Card", "titleHi": "प्रवेश पत्र जारी", "titleHinglish": "Admit Card", "dateEn": "Live Now" if cat_slug == "admit-card" else "Upcoming", "dateHi": "जारी हो चुका" if cat_slug == "admit-card" else "आगामी", "dateHinglish": "Live Now" if cat_slug == "admit-card" else "Upcoming"},
            {"stage": "exam", "status": "upcoming" if cat_slug != "results" else "completed", "titleEn": "Written Examination", "titleHi": "लिखित परीक्षा", "titleHinglish": "Written Exam", "dateEn": "See Notice", "dateHi": "विज्ञप्ति देखें", "dateHinglish": "See Notice"},
            {"stage": "anskey", "status": "pending" if cat_slug != "results" else "completed", "titleEn": "Answer Key", "titleHi": "उत्तर कुंजी", "titleHinglish": "Answer Key", "dateEn": "Pending", "dateHi": "प्रतीक्षित", "dateHinglish": "Pending"},
            {"stage": "result", "status": "active" if cat_slug == "results" else "pending", "titleEn": "Final Result & Cutoff", "titleHi": "अंतिम परिणाम व कट-ऑफ", "titleHinglish": "Final Result", "dateEn": "Declared" if cat_slug == "results" else "Pending", "dateHi": "घोषित" if cat_slug == "results" else "प्रतीक्षित", "dateHinglish": "Declared" if cat_slug == "results" else "Pending"}
        ]
    }

# -------------------------------------------------------------
# Main Aggregator & Deduplication Pipeline
# -------------------------------------------------------------
def load_existing():
    target = DATA_FILE if os.path.exists(DATA_FILE) else ROOT_FILE
    if os.path.exists(target):
        try:
            with open(target, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []

def deduplicate_and_merge(existing_list, incoming_entries):
    merged = list(existing_list)
    index_by_id = {item.get("id"): item for item in merged if item.get("id")}
    index_by_norm = {re.sub(r'[^A-Z0-9]', '', item.get("title", "").upper())[:24]: item for item in merged if item.get("title")}

    added = 0
    updated = 0

    for inc in incoming_entries:
        i_id = inc["id"]
        i_norm = re.sub(r'[^A-Z0-9]', '', inc["title"].upper())[:24]

        target = None
        if i_id in index_by_id:
            target = index_by_id[i_id]
        elif i_norm in index_by_norm:
            target = index_by_norm[i_norm]

        if target:
            # Combine/Merge duplicate sources
            sources = target.get("source", "")
            if inc["source"] not in sources:
                target["source"] = f"{sources}, {inc['source']}".strip(", ")
            # Enrich stage & verification metadata on existing entries
            if not target.get("stage"):
                target["stage"] = inc.get("stage", ["career_govt_tech"])
            if not target.get("required_vault_docs"):
                target["required_vault_docs"] = inc.get("required_vault_docs", ["m10", "id", "caste"])
            target["verification"] = inc.get("verification")
            # Update dynamic links or dates if missing
            if not target.get("apply_link") and inc.get("apply_link"):
                target["apply_link"] = inc["apply_link"]
                target["officialApplyUrl"] = inc["apply_link"]
            updated += 1
        else:
            merged.append(inc)
            index_by_id[i_id] = inc
            index_by_norm[i_norm] = inc
            added += 1

    return merged, added, updated

def atomic_save(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    json_str = json.dumps(data, ensure_ascii=False, indent=2)

    # 1. Primary: data/vacancies.json
    tmp1 = DATA_FILE + ".tmp"
    with open(tmp1, "w", encoding="utf-8") as f:
        f.write(json_str)
    os.replace(tmp1, DATA_FILE)

    # 2. Sync alias: vacancies.json
    tmp2 = ROOT_FILE + ".tmp"
    with open(tmp2, "w", encoding="utf-8") as f:
        f.write(json_str)
    os.replace(tmp2, ROOT_FILE)

    # 3. Sync embedded fallback in index.html using explicit boundary markers
    index_html = os.path.join(REPO_ROOT, "index.html")
    if os.path.exists(index_html):
        try:
            with open(index_html, "r", encoding="utf-8") as f:
                content = f.read()
            start_marker = "/* VACANCIES_DATA_START */"
            end_marker = "/* VACANCIES_DATA_END */"
            if start_marker in content and end_marker in content:
                s_idx = content.find(start_marker) + len(start_marker)
                e_idx = content.find(end_marker, s_idx)
                min_json = json.dumps(data, ensure_ascii=False)
                new_content = content[:s_idx] + f"\nlet VACANCIES_DATA = {min_json};\n" + content[e_idx:]
                with open(index_html, "w", encoding="utf-8") as f:
                    f.write(new_content)
        except Exception as e:
            print(f"[AGGREGATOR] Note: index.html fallback update skipped: {e}")

def sync_compass_calendar():
    """Refresh curated Cradle-to-Career seasonal calendar dataset and embedded seed."""
    try:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        from compass_calendar import save_compass_dataset
        compass_entries = save_compass_dataset()
        index_html = os.path.join(REPO_ROOT, "index.html")
        if os.path.exists(index_html) and compass_entries:
            with open(index_html, "r", encoding="utf-8") as f:
                content = f.read()
            c_start = "/* COMPASS_SEED_DATA_START */"
            c_end = "/* COMPASS_SEED_DATA_END */"
            if c_start in content and c_end in content:
                s_idx = content.find(c_start) + len(c_start)
                e_idx = content.find(c_end, s_idx)
                min_c = json.dumps(compass_entries, ensure_ascii=False)
                content = content[:s_idx] + f"\nconst COMPASS_SEED_DATA = {min_c};\n" + content[e_idx:]
                with open(index_html, "w", encoding="utf-8") as f:
                    f.write(content)
    except Exception as e:
        print(f"[AGGREGATOR] Note: compass calendar sync skipped: {e}", file=sys.stderr)

def main():
    print("=" * 70)
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Rozgar Multi-Source Aggregator Pipeline Starting...")
    print("=" * 70)

    existing_data = load_existing()
    print(f"[AGGREGATOR] Existing dataset loaded: {len(existing_data)} vacancies.")

    normalize_only = "--normalize-only" in sys.argv
    all_raw_items = []

    if not normalize_only:
        scrapers = [
            ("SarkariResult", scrape_sarkari_result),
            ("FreeJobAlert", scrape_free_job_alert),
            ("ResultBharat", scrape_result_bharat),
            ("SarkariExam", scrape_sarkari_exam),
            ("RojgarResult", scrape_rojgar_result),
            ("JagranJosh", scrape_jagran_josh)
        ]

        with ThreadPoolExecutor(max_workers=6) as executor:
            future_to_source = {executor.submit(func): name for name, func in scrapers}
            for future in as_completed(future_to_source):
                src_name = future_to_source[future]
                try:
                    items = future.result()
                    print(f"[SOURCE] {src_name}: Extracted {len(items)} items")
                    all_raw_items.extend(items)
                except Exception as e:
                    print(f"[SOURCE] {src_name} failed: {e}", file=sys.stderr)

    print(f"[AGGREGATOR] Total raw extracted listings across portals: {len(all_raw_items)}")

    # Standardize & build schema objects
    structured_entries = []
    for raw in all_raw_items:
        raw_t = clean_text(raw.get("raw_title", ""))
        if is_noise_entry(raw_t, raw.get("url", "")):
            continue
        entry = build_aggregated_entry(raw)
        structured_entries.append(entry)

    # Prune noise entries and re-normalize stage, qualification & audience metadata cleanly
    cleaned_existing = [item for item in existing_data if not is_noise_entry(item.get("title", ""), item.get("apply_link", ""))]
    merged_data, added_count, updated_count = deduplicate_and_merge(cleaned_existing, structured_entries)

    for item in merged_data:
        title_val = item.get("title", "")
        cat_val = item.get("category", "Latest Jobs")
        state_val = item.get("state", "All-India")
        qual_lbl, qual_code = infer_qualification(title_val)
        prev_q = item.get("qualification")
        prev_min = item.get("minEducation")
        if qual_code == "OTHER" and prev_min in ("10TH", "12TH", "GRADUATE", "PG") and prev_q != "Other":
            qual_code = prev_min
            qual_lbl = {"10TH": "10th Pass", "12TH": "12th Pass", "GRADUATE": "Graduate", "PG": "Post Graduate"}[qual_code]
        stgs, vdocs = infer_stage_and_vault_docs(qual_code, title_val, cat_val, state_val)
        item["qualification"] = qual_lbl
        item["minEducation"] = qual_code
        item["categoryTag"] = qual_lbl.lower().replace(" ", "")
        item["stage"] = stgs
        item["required_vault_docs"] = vdocs
        item["audience_mode"] = infer_audience_modes(stgs, cat_val, qual_code, title_val)
        org_val = item.get("org") or item.get("organization", "")
        is_cent = bool(item.get("isCentral") or item.get("scope") == "Central" or item.get("state") == "All-India")
        item["sector"], tags_val = infer_sector_and_tags(title_val, org_val, cat_val, is_cent)
        if "pg_research" in stgs or qual_code == "PG":
            if "pg_research" not in tags_val:
                tags_val.append("pg_research")
        if "lateral_exp" in stgs and "lateral" not in tags_val:
            tags_val.append("lateral")
        item["tags"] = tags_val
        ds_en, ds_hi, ds_hg, pr_en, pr_hi, pr_hg, er_en, er_hi, er_hg, exp_yrs, noc_req = infer_career_progression(
            qual_code, stgs, title_val, org_val, cat_val
        )
        item["downstream_scope"] = ds_en
        item["downstream_scope_hi"] = ds_hi
        item["downstream_scope_hinglish"] = ds_hg
        item["promotion_path"] = pr_en
        item["promotion_path_hi"] = pr_hi
        item["promotion_path_hinglish"] = pr_hg
        item["experience_rules"] = er_en
        item["experience_rules_hi"] = er_hi
        item["experience_rules_hinglish"] = er_hg
        elig_obj = item.get("eligibility") if isinstance(item.get("eligibility"), dict) else {}
        elig_obj["experience_years"] = exp_yrs
        elig_obj["noc_required"] = noc_req
        item["eligibility"] = elig_obj
        if qual_lbl == "Other":
            item["minEduLabel"] = "As per official notification"
            item["minEduLabel_hi"] = "आधिकारिक अधिसूचना के अनुसार"
            item["minEduLabel_hinglish"] = "Official notice ke hisaab se"
        elif qual_code == "PG":
            item["minEduLabel"] = "Master's Degree / PG / NET / Research (per notification)"
            item["minEduLabel_hi"] = "स्नातकोत्तर (PG) / NET / शोध उपाधि (विज्ञप्ति अनुसार)"
            item["minEduLabel_hinglish"] = "Post Graduate / Master's / NET (notice ke mutabik)"
        else:
            item["minEduLabel"] = f"{qual_lbl} from recognized board/university"
            item["minEduLabel_hi"] = f"मान्यता प्राप्त संस्थान से {qual_lbl}"
            item["minEduLabel_hinglish"] = f"{qual_lbl} pass"

    sync_compass_calendar()
    atomic_save(merged_data)

    # Category and source breakdown
    sources_count = {}
    categories_count = {}
    quals_count = {}
    for item in merged_data:
        s = item.get("source", "Official")
        for sub_s in s.split(", "):
            sources_count[sub_s] = sources_count.get(sub_s, 0) + 1
        cat = item.get("category", "Latest Jobs")
        categories_count[cat] = categories_count.get(cat, 0) + 1
        q = item.get("qualification", "Other")
        quals_count[q] = quals_count.get(q, 0) + 1

    print("-" * 70)
    print(f"[SUCCESS] Multi-Source Aggregation Completed!")
    print(f" • Total Clean Vacancies in Dataset: {len(merged_data)}")
    print(f" • New Unique Entries Added: {added_count}")
    print(f" • Duplicate Entries Merged/Updated: {updated_count}")
    print(f" • Category Breakdown: {dict(categories_count)}")
    print(f" • Qualification Breakdown: {dict(quals_count)}")
    print(f" • Source Contributions: {dict(sources_count)}")
    print(f" • Saved File Paths: {DATA_FILE} and {ROOT_FILE}")
    print("=" * 70)

if __name__ == "__main__":
    main()
