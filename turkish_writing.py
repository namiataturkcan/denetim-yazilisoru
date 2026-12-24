"""Local Turkish checks. Offsets always refer to the input, never the folded form."""

import itertools
import json
import logging
import re
from pathlib import Path
from threading import Lock

from rapidfuzz.distance import DamerauLevenshtein

RULES = json.loads(Path(__file__).with_name("yazim.json").read_text(encoding="utf8"))
LABELS = {
    "confirmed": "Doğrulanmış yazım hatası",
    "possible": "Muhtemel yazım veya bağlam hatası",
    "style": "Kurumsal yazım tercihi ve üslup önerisi",
}
WORD = re.compile(r"\b[a-zçğıöşüâîû]+\b", re.IGNORECASE)
ALPHABET = "abcçdefgğhıijklmnoöprsştuüvyz"
TDK = "https://tdk.gov.tr/icerik/yazim-kurallari/"


def lower(s):
    return s.translate(str.maketrans("Iİ", "ıi")).lower()


def upper(s):
    return s.translate(str.maketrans("ıi", "Iİ")).upper()


def like(form, replacement):
    if form.isupper():
        return upper(replacement)
    if form[0].isupper():
        return upper(replacement[:1]) + replacement[1:]
    return replacement


def metadata(source, mechanism, level):
    title, url, date = RULES["sources"][source]
    if url and not url.startswith("https:"):
        url = TDK + url + "/"
    if level == "confirmed" and not date:
        level = "possible"
    return {
        "level": level,
        "category": LABELS[level],
        "mechanism": mechanism,
        "source": url or title,
        "basis": title,
        "verified_at": date,
    }


# Only the immutable public dictionary is shared. Zeyrek 0.1.3 logs input at WARNING.
_model = None
_load_lock = Lock()


def analyzer():
    global _model
    with _load_lock:
        if _model is None:
            import zeyrek

            logging.getLogger("zeyrek.rulebasedanalyzer").disabled = True
            _model = zeyrek.MorphAnalyzer()
    return _model


def analyses(word):
    # Single-token API avoids NLTK sentence tokenizers and runtime downloads.
    model = analyzer()
    try:
        return model._parse(word)
    except AttributeError as exc:
        # Zeyrek 0.1.3's optional pruning path still calls a Java map method.
        # An ambiguous analysis is never evidence that a token is invalid.
        if exc.name not in ("addOrIncrement", "getState"):
            raise
        return None


def edits(word):
    for i in range(len(word) + 1):
        a, b = word[:i], word[i:]
        if len(b) > 1:
            yield a + b[1] + b[0] + b[2:]
        if b:
            yield a + b[1:]
        for c in ALPHABET:
            yield a + c + b
            if b:
                yield a + c + b[1:]


def morphology(word):
    if analyses(word) != []:
        return None
    # Prefer domain stems even with a suffix. Validate the *entire* candidate.
    candidates = set()
    for stem in RULES["preferred"]:
        for n in (len(stem) - 1, len(stem), len(stem) + 1):
            if n <= len(word) and DamerauLevenshtein.distance(word[:n], stem, score_cutoff=1) == 1:
                candidates.add(stem + word[n:])
    stems = analyzer().analyzer.stem_transitions
    for form in edits(word):
        if form in stems.single_stems or form in stems.multi_stems:
            candidates.add(form)
    preferred = tuple(RULES["preferred"])
    for form in sorted(candidates, key=lambda s: (not s.startswith(preferred), abs(len(s) - len(word)), s))[
        :12
    ]:
        if form == word:
            continue
        for reading in analyses(form) or ():
            if reading.dict_item.lemma[0].islower():
                parts = " + ".join(part for _, part in reading.morphemes if part)
                return (
                    form,
                    f"Bir harf işlemiyle çözümlenebilen aday. Kök ve ekler “{parts}”. Anlamı kontrol edin.",
                )
    return None


CORRECTIONS = {
    wrong: (right, source)
    for source, pairs in RULES["corrections"].items()
    for wrong, right in pairs.items()
}
EXACT = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in sorted(CORRECTIONS, key=len, reverse=True)) + r")\b"
)
MONTHS = "ocak|şubat|mart|nisan|mayıs|haziran|temmuz|ağustos|eylül|ekim|kasım|aralık"
EXCEPTIONS = {lower(w) for w in RULES["exceptions"]}


def inspect_text(value, protected, existing, cache):
    folded = lower(value)
    found = []
    blocked = [span for span in protected if not re.fullmatch(r"\w+[’‘ʼ']\w+", value[slice(*span)])]
    for match in re.finditer(r"https?://\S+|www\.\S+|\S{1,128}@\S+|\b[\w-]+(?:-[\w-]+)+\b", value):
        blocked.append(match.span())
    words = list(WORD.finditer(value))
    blocked.extend(
        m.span()
        for m in words
        if lower(m.group()) in EXCEPTIONS and not re.match(r"[’']", value[m.end() :])
    )
    occupied = [(f["start"], f["end"]) for f in existing]

    def overlaps(start, end, spans):
        return any(a < end and start < b for a, b in spans)

    def add(span, after, rule, reason, src, level="confirmed", method="Yazım kuralı"):
        a, b = span
        if value[a:b] == after or overlaps(a, b, blocked) or overlaps(a, b, occupied):
            return
        if rule in ("spelling", "inflection", "unvan", "context") and overlaps(a, b, protected):
            return
        found.append(
            dict(
                start=a,
                end=b,
                before=value[a:b],
                after=after,
                rule=rule,
                reason=reason,
                conditional=level == "possible" or not RULES["sources"][src][2],
                **metadata(src, method, level),
            )
        )
        occupied.append(span)

    check_dictionary(value, folded, words, add)
    check_rules(value, folded, add)
    check_context(value, folded, words, add)

    for m in words:
        w = m.group()
        if (
            not 5 <= len(w) <= 30
            or (not w.islower() and not (m.start() == 0 and w.istitle()))
            or overlaps(*m.span(), protected)
            or overlaps(*m.span(), blocked)
            or overlaps(*m.span(), occupied)
        ):
            continue
        word = lower(w)
        if word not in cache:
            if len(cache) >= 10000:
                cache.clear()
            cache[word] = morphology(word)
        if cache[word]:
            after, reason = cache[word]
            add(
                m.span(),
                like(w, after),
                "morphology",
                reason,
                "morph",
                "possible",
                "Zeyrek + Damerau-Levenshtein",
            )
    return found


def check_dictionary(value, folded, words, add):
    for m in EXACT.finditer(folded):
        right, src = CORRECTIONS[m.group()]
        add(
            m.span(),
            like(value[m.start() : m.end()], right),
            "spelling",
            f"Bu kullanım için önerilen biçim “{right}”.",
            src,
            method="Yanlış–doğru sözlüğü",
        )
    for m in words:
        w = lower(m.group())
        for stem, (right, src) in RULES["stems"].items():
            if w.startswith(stem):
                form = right + w[len(stem) :]
                target = right.split()[-1]
                if len(w) <= 30 and (
                    w == stem
                    or any(r.dict_item.lemma == target for r in (analyses(form.split()[-1]) or ()))
                ):
                    add(
                        m.span(),
                        like(m.group(), form),
                        "unvan" if stem == "unvan" else "inflection",
                        f"“{right}” biçimine gelen ekler korunur.",
                        src,
                        method="Sözlük + Zeyrek",
                    )


def check_rules(value, folded, add):
    suffixes = {
        "ne": "ye",
        "na": "ye",
        "nın": "nin",
        "nun": "nin",
        "nün": "nin",
        "ya": "ye",
        "da": "de",
        "dan": "den",
        "yı": "yi",
    }
    # MEB is pronounced as a word, the other abbreviations here letter by letter.
    for m in re.finditer(
        r"\b(TBMM|TDK|SGK|MEB|KKBS|EBYS)([’']?)(nin|nın|nun|nün|ne|na|ye|ya|de|da|den|dan|yi|yı|in|ın|e|a|i|ı)\b",
        value,
    ):
        forms = {**suffixes, "in": "nin", "ın": "nin", "e": "ye", "a": "ye", "i": "yi", "ı": "yi"}
        if m[1] == "MEB":
            forms = {k: {"ye": "e", "yi": "i", "nin": "in"}.get(v, v) for k, v in forms.items()}
            forms.update({"ye": "e", "yi": "i", "nin": "in"})
        if not m[2] or forms.get(m[3], m[3]) != m[3]:
            add(
                m.span(),
                m[1] + (m[2] or "’") + forms.get(m[3], m[3]),
                "abbreviation",
                "Kısaltma eki kesmeyle ayrılır ve burada son harfin okunuşuna uyar.",
                "short",
            )
    for m in re.finditer(r"\b(?:ankara|istanbul|izmir|türkiye)(?=[’\x27]| il[iç]| cumhuriyeti\b)", folded):
        if value[m.start()].islower():
            add(m.span(), like("Ad", m.group()), "proper_case", "Yer adı büyük harfle başlar.", "capitals")
    for m in re.finditer(
        r"\b(Ankara|İstanbul|İzmir|Türkiye)(da|de|dan|den|ya|ye|a|e|nin|nın|un|in)\b", value
    ):
        add(
            m.span(),
            m[1] + "’" + m[2],
            "proper_suffix",
            "Özel ada gelen durum eki kesmeyle ayrılır.",
            "apostrophe",
        )
    for m in re.finditer(r"\b\d{1,2} (" + MONTHS + r") \d{4}\b", folded):
        if value[m.start(1)].islower():
            add(
                m.span(1),
                like("Ay", m[1]),
                "date",
                "Belirli tarihlerde ay adları büyük harfle başlar.",
                "capitals",
            )
    for m in re.finditer(r"\b(\d{1,2})\. *(" + MONTHS + r")\. *(\d{4})\b", folded):
        add(
            m.span(),
            f"{m[1]} {like('Ay', m[2])} {m[3]}",
            "date",
            "Yazıyla verilen ayın iki yanına nokta konmaz.",
            "punctuation",
        )
    for m in re.finditer(r"[%‰][ \u00a0]+\d+", value):
        add(
            m.span(),
            re.sub(r"\s", "", m.group()),
            "percent",
            "Yüzde ve binde işaretleri sayıya bitişir.",
            "number",
        )
    for m in re.finditer(r"\b\d+\.['’](?:[iıuü]nc[ıiuü]|nc[ıiuü])\b", value):
        add(
            m.span(),
            m.group().replace(".", ""),
            "ordinal",
            "Sıra ekiyle birlikte nokta kullanılmaz.",
            "number",
        )
    for m in re.finditer(r"(?<=\w)[ \u00a0]+[,;:!?]|(?<=\w)[ \u00a0]+\.(?!\.)", value):
        add(m.span(), m.group()[-1], "punctuation", "İşaret önceki sözcüğe bitişir.", "punctuation")
    for m in re.finditer(r"(?<=[^\W\d_])[,;:!?](?=[^\W\d_])", value):
        add(m.span(), m.group() + " ", "punctuation", "İşaretten sonra boşluk bırakılır.", "punctuation")


def check_context(value, folded, words, add):
    for m in re.finditer(r"\b(?:halinde|haline|haliyle|hala)\b", folded):
        original = value[m.start() : m.end()]
        form = m.group().replace("a", "â")
        add(
            m.span(),
            like(original, form),
            "circumflex",
            "Durum veya henüz anlamı kastediliyorsa düzeltme işareti kullanılır.",
            "accent",
            "possible",
        )
    for m in re.finditer(
        r"\b(resmi|milli|askeri|hukuki|idari) (?=gazete\w*|eğitim\w*|okul\w*|işlem\w*|izin\w*|kurum\w*|personel\w*|belge\w*|tatil\w*)",
        folded,
    ):
        add(
            m.span(1),
            value[m.start() : m.end(1) - 1] + ("Î" if value[m.end(1) - 1] == "İ" else "î"),
            "circumflex",
            "Sıfat anlamında nispet eki düzeltme işareti alır.",
            "accent",
            "possible",
        )
    for m in re.finditer(
        r"\b(bende|sende|bizde|sizde|onlarda|oda|onunda|bununda|bizimde|benimde|seninde) (?=bu|bir|aynı|istiyor|katıl|gel|gör|yap|varım|düşün)",
        folded,
    ):
        w = value[m.start(1) : m.end(1)]
        if " " not in w:
            add(
                m.span(1),
                w[:-2] + " " + w[-2:],
                "conjunction_de",
                "“Dahi” anlamı varsa bağlaç ayrı yazılır.",
                "de",
                "possible",
            )
    for m in re.finditer(
        r"\b(?:(?:ev|bölge|ilçe|şehir|ülke|iş yeri) de|(?:okul|kurum|kadro) da)(?:ki|kiler)?\b|\b\w{3,}(?:de|da|te|ta) ki\b",
        folded,
    ):
        w = value[m.start() : m.end()]
        add(
            m.span(),
            w.replace(" ", ""),
            "suffix",
            "Yer bildiren ek veya sıfat yapan -ki kastediliyorsa bitişik yazılır.",
            "kiSuffix" if m.group().endswith("ki") else "locative",
            "possible",
        )
    for m in re.finditer(r"\b[\w]+[’'](?:da|de|ta|te) ki\b", value):
        add(
            m.span(),
            value[m.start() : m.end()].replace(" ", ""),
            "suffix",
            "Yer bildiren ekten sonra sıfat yapan -ki bitişik yazılır.",
            "kiSuffix",
            "possible",
        )
    for m in re.finditer(r"\b(?:birçok sayıda|çok sayıda birçok)\b", folded):
        add(
            m.span(),
            like(value[m.start() : m.end()], "çok sayıda"),
            "redundancy",
            "İki nicelik ifadesinden biri yeterli olabilir.",
            "style",
            "style",
            "Üslup denetimi",
        )
    for a, b in itertools.pairwise(words):
        if (
            lower(a.group()) == lower(b.group())
            and value[a.end() : b.start()].isspace()
            and lower(a.group())
            not in {
                "tekrar",
                "tek",
                "sık",
                "zaman",
                "yer",
                "yavaş",
                "ayrı",
                "peş",
                "ara",
                "adım",
                "uzun",
                "üst",
                "baş",
                "gün",
                "bir",
                "ya",
                "ne",
                "hem",
            }
        ):
            add(
                (a.start(), b.end()),
                a.group(),
                "repeat",
                "Ardışık tekrar bilinçli bir ikileme olabilir.",
                "examples",
                "possible",
                "Tekrar denetimi",
            )

    check_phrases(words, value, add)


def check_phrases(words, value, add):
    tokens = [lower(w.group()) for w in words]
    for phrase in RULES["phrases"]:
        target = lower(phrase).split()
        for i in range(len(words) - len(target) + 1):
            group = words[i : i + len(target)]
            start, end = group[0].start(), group[-1].end()
            raw = value[start:end]
            if abs(len(raw) - len(phrase)) > 1:
                continue
            if " ".join(t.group() for t in group) != raw:
                continue
            changed = [j for j, t in enumerate(target) if tokens[i + j] != t]
            if not changed and phrase[0].isupper() and raw != phrase and not raw.isupper():
                add(
                    (start, end),
                    phrase,
                    "region",
                    "Bölge adının kelimeleri büyük harfle başlar.",
                    "capitals",
                )
            if len(changed) != 1 or len(target) < 2:
                continue
            j = changed[0]
            # Do not suggest another case suffix on a valid inflection of the same stem.
            if (
                tokens[i + j].startswith(target[j][:5])
                and len(target[j]) > 5
                and any(
                    x.stem == y.stem
                    for x in (analyses(tokens[i + j]) or ())
                    for y in (analyses(target[j]) or ())
                )
            ):
                continue
            if DamerauLevenshtein.distance(tokens[i + j], target[j], score_cutoff=1) == 1:
                add(
                    (start, end),
                    like(raw, phrase),
                    "context",
                    "Diğer sözcükler bilinen ifadeyle eşleşiyor. Anlamı asıl belgeyle karşılaştırın.",
                    "examples",
                    "possible",
                    "RapidFuzz · ifade bağlamı",
                )
