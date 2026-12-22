"""Pull 'years of experience required' and posted pay out of a job description."""
import html
import re

DASH = r"(?:-|–|—|to|‑)"


def clean(text):
    """HTML (possibly escaped twice) -> plain text on one line."""
    t = html.unescape(html.unescape(text or ""))
    t = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", ". ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t.replace("\xa0", " ")).strip()


# ------------------------------------------------------------------ experience
YEARS_RE = re.compile(
    rf"(?<![\d.$])(\d{{1,2}})\s*(?:\+|plus)?\s*(?:{DASH}\s*(\d{{1,2}})\s*\+?\s*)?(?:years?|yrs?)\b", re.I)
MASTERS_RE = re.compile(r"\b(master'?s?|m\.?s\.?|m\.?tech|m\.?e\.?|msee|msc|graduate degree)\b", re.I)
PHD_ONLY_RE = re.compile(r"\bph\.?d\b", re.I)
EXPERIENCE_RE = re.compile(r"experien|industry|working in|track record", re.I)
SKIP_RE = re.compile(r"\b(old|age|anniversar|founded|history|warranty|over the (past|last|next)|in business)", re.I)


def parse_experience(text):
    """Return (min_years, max_years) or (None, None).

    Postings often list alternatives (BS + 8 yrs / MS + 6 yrs / PhD + 3 yrs); for an
    M.Tech the Master's line is the one that applies, so that is preferred."""
    hits = []
    for m in YEARS_RE.finditer(text):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else None
        if lo > 25 or (hi is not None and (hi > 30 or hi < lo)):
            continue
        around = text[max(0, m.start() - 90): m.end() + 70]
        if not EXPERIENCE_RE.search(around) or SKIP_RE.search(text[max(0, m.start() - 40): m.end() + 25]):
            continue
        # the sentence/clause this number sits in
        # the clause this number belongs to: back to the nearest "or" / comma / semicolon / full stop
        before = text[max(0, m.start() - 100): m.start()]
        cut = max(before.rfind(" or "), before.rfind(","), before.rfind(";"), before.rfind(". "))
        clause = before[cut + 1:] + m.group(0)
        hits.append((lo, hi, clause))
    if not hits:
        return None, None
    masters = [h for h in hits if MASTERS_RE.search(h[2])]
    not_phd = [h for h in hits if not (PHD_ONLY_RE.search(h[2]) and not MASTERS_RE.search(h[2]))]
    pool = masters or not_phd or hits
    lo, hi, _ = min(pool, key=lambda h: h[0])
    return lo, hi


# ------------------------------------------------------------------ pay
NUM = r"(\d{1,3}(?:[,.]\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d+)?)\s*([kKmM]|lakhs?|lacs?|lpa|L\b)?"
SYM = r"(?:US\s?\$|CA\s?\$|C\$|\$|£|€|₹|INR|Rs\.?|USD|CAD|EUR|GBP)"
PAY_RES = [
    # $120,000 - $180,000   /  $153K – $193.5K  / ₹12L - ₹18L
    re.compile(rf"(?P<cur>{SYM})\s?{NUM}\s*(?:USD|CAD)?\s*{DASH}\s*{SYM}?\s?{NUM}", re.I),
    # 120,000 USD - 180,000 USD   /  20 USD – 71 USD
    re.compile(rf"{NUM}\s*(?P<cur>USD|CAD|EUR|GBP|INR)\s*{DASH}\s*{NUM}\s*(?:USD|CAD|EUR|GBP|INR)", re.I),
]
CUR_SIGN = {"$": "$", "us$": "$", "usd": "$", "ca$": "C$", "c$": "C$", "cad": "C$", "£": "£", "gbp": "£",
            "€": "€", "eur": "€", "₹": "₹", "inr": "₹", "rs": "₹", "rs.": "₹"}


def _num(n, suffix):
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", n) and "," not in n:  # 120.000 written European style
        n = n.replace(".", "")
    v = float(n.replace(",", ""))
    s = (suffix or "").lower()
    if s == "k":
        v *= 1_000
    elif s == "m":
        v *= 1_000_000
    elif s.startswith(("lakh", "lac", "lpa", "l")):
        v *= 100_000
    return v


def _short(v, cur):
    if cur == "₹":
        return f"₹{v / 100_000:.1f}L".replace(".0L", "L")
    if v >= 1000:
        k = round(v / 1000, 1)
        return f"{cur}{k:.0f}K" if k == int(k) else f"{cur}{k:.1f}K"
    return f"{cur}{v:.0f}"


def parse_pay(text):
    """Return a short pay string like '$120K – $190K /yr' or '$20 – $71 /hr', or None."""
    lows, highs, cur, hourly = [], [], None, False
    for rx in PAY_RES:
        for m in rx.finditer(text):
            g = m.groupdict()
            parts = re.findall(NUM, m.group(0))
            if len(parts) < 2:
                continue
            (n1, s1), (n2, s2) = parts[0], parts[-1]
            if not s1 and s2.lower() == "k":  # "$150 - $200K" means both are thousands
                s1 = s2
            try:
                a, b = _num(n1, s1), _num(n2, s2)
            except ValueError:
                continue
            if b < a or a <= 0:
                continue
            tail = text[m.end(): m.end() + 60].lower()
            head = text[max(0, m.start() - 80): m.start()].lower()
            is_hr = bool(re.search(r"per hour|/\s?hr|/\s?hour|hourly|an hour", head + " " + tail))
            if not is_hr and a < 1000:  # e.g. '5 - 10' that is not money
                continue
            if is_hr and b > 500:
                continue
            lows.append(a)
            highs.append(b)
            cur = cur or CUR_SIGN.get(g["cur"].lower().replace(" ", ""), "$")
            hourly = hourly or is_hr
    if not lows:
        return None
    unit = " /hr" if hourly else " /yr"
    return f"{_short(min(lows), cur)} – {_short(max(highs), cur)}{unit}"


# ------------------------------------------------------------------ remote / hybrid
LOC_REMOTE_RE = re.compile(r"\bremote\b|work from home|\bwfh\b|anywhere|virtual|telecommut", re.I)
REMOTE_TEXT_RE = re.compile(
    r"(fully|100%|completely)\s+remote|remote[- ]first|work(ing)? from home|\bwfh\b|"
    r"(role|position|job|opportunity) (is|can be|will be) (fully |a )?remote|"
    r"remote (role|position|opportunity|work(er)?s? (is|are) (welcome|considered|possible))|"
    r"open to remote|remote (candidates|applicants)|work remotely", re.I)
HYBRID_TEXT_RE = re.compile(
    r"hybrid (work|role|position|model|schedule|working|arrangement|setup)|"
    r"(role|position|job) (is|will be) hybrid|\bhybrid\b.{0,40}\b(days?|office|on-?site)\b|"
    r"work(ing)? (from home|remotely).{0,30}\b(days?|week)\b", re.I)


def parse_workplace(text="", location="", structured=""):
    """'Remote', 'Hybrid', 'On-site' or None (unknown)."""
    s = (structured or "").lower().replace("-", "").replace(" ", "")
    if s in ("remote", "fullyremote"):
        return "Remote"
    if s == "hybrid":
        return "Hybrid"
    if LOC_REMOTE_RE.search(location or ""):
        return "Remote"
    if HYBRID_TEXT_RE.search(text or ""):  # "work from home 2 days a week" is hybrid, so check it first
        return "Hybrid"
    if REMOTE_TEXT_RE.search(text or ""):
        return "Remote"
    if s in ("onsite", "inoffice"):
        return "On-site"
    return None
