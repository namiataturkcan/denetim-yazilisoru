"""Session-local editorial decisions, independent of source workbooks and model calls."""

import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from html import escape

import streamlit as st

from district_validation import DistrictDirectory
from summary_proofreading import DISTRICT_REFERENCE, VERSION, inspect_summary
from turkish_writing import LABELS


def revised(original, items, decisions):
    """Rebuild from the original so an earlier edit never shifts later offsets."""
    result = original
    boundary = len(original)
    for i, f in sorted(enumerate(items), key=lambda pair: pair[1]["start"], reverse=True):
        if i not in decisions or decisions[i] is None:
            continue
        a, b = f["start"], f["end"]
        if not (0 <= a < b <= boundary and original[a:b] == f["before"]):
            raise ValueError("Öneriler çakışıyor. Önce aynı bölgedeki kararı geri alın.")
        result = result[:a] + decisions[i] + result[b:]
        boundary = a
    return result


def highlighted(original, items):
    # Broad editorial hints never conceal a more specific spelling error.
    parts = []
    cursor = 0
    for item in sorted(items, key=lambda f: (f["start"], f["end"])):
        if item.get("manual") and len(items) > 1 and item["before"] == original.strip():
            continue
        a, b = item["start"], item["end"]
        if a < cursor:
            continue
        parts.append(escape(original[cursor:a]))
        parts.append(f'<mark class="proof-{item["level"]}">{escape(original[a:b])}</mark>')
        cursor = b
    parts.append(escape(original[cursor:]))
    return '<div class="proof-text">' + "".join(parts) + "</div>"


def approved_csv(groups, state):
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Evrak No", "Satır", "Özgün özet", "Onaylanan değişikliklerle özet"])
    for row, decisions in state.items():
        if not any(v is not None for v in decisions.values()):
            continue
        items = groups[row]
        original = items[0]["summary"]
        values = [items[0]["document"], str(row), original, revised(original, items, decisions)]
        writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
    return out.getvalue().encode("utf-8-sig")


def editor(items, scope, identity):
    if not items:
        return
    groups = defaultdict(list)
    for f in items:
        groups[f["row"]].append(f)
    key = scope + "_proof"
    if st.session_state.get(key, {}).get("id") != identity:
        st.session_state[key] = {"id": identity, "decisions": {}}
    state = st.session_state[key]["decisions"]
    totals = Counter(f["level"] for f in items)
    st.markdown(
        " ".join(
            f'<span class="proof-tag proof-{level}">{label} · {totals[level]}</span>'
            for level, label in LABELS.items()
        ),
        unsafe_allow_html=True,
    )
    row = next(iter(groups))
    if len(groups) > 1:
        row = st.selectbox(
            "İncelenecek özet",
            list(groups),
            format_func=lambda n: f"Evrak {groups[n][0]['document']} · Satır {n} · {len(groups[n])} öneri",
            key=key + identity,
        )
    selected = groups[row]
    value = selected[0]["summary"]
    decisions = state.setdefault(row, {})
    st.caption("Özgün özet · İşaretler kaynak metni değiştirmez.")
    st.html(highlighted(value, selected))
    for i, f in enumerate(selected):
        prefix = f"{key}_{identity}_{row}_{i}"

        def visible(s):
            return s.replace(" ", "␣").replace("\u00a0", "⍽") if not s.strip() else s

        with st.container(border=True):
            st.html(
                f'<span class="proof-tag proof-{f["level"]}">{f["category"]}</span> '
                f"<b>{escape(visible(f['before']))} → {escape(visible(f['after']))}</b>"
            )
            st.text(f["reason"])
            basis = f["basis"]
            if f["source"].startswith("https://"):
                basis = f"[{basis}]({f['source']})"
            st.caption(
                f["mechanism"] + " · " + basis + (" · " + f["verified_at"] if f["verified_at"] else "")
            )
            if i in decisions:
                st.caption("Reddedildi" if decisions[i] is None else "Onaylandı")
                if st.button("Kararı geri al", key=prefix + "undo"):
                    del decisions[i]
                    st.rerun()
                continue
            replacement = f["after"]
            if f.get("manual"):
                replacement = st.text_input(
                    "Kendi düzeltmenizi yazın", value=f["before"], key=prefix + "edit"
                )
            left, right = st.columns(2)
            if left.button(
                "Düzelt", key=prefix + "yes", disabled=not replacement.strip() or replacement == f["before"]
            ):
                try:
                    revised(value, selected, {**decisions, i: replacement})
                except ValueError as e:
                    st.error(str(e))
                else:
                    decisions[i] = replacement
                    st.rerun()
            if right.button("Reddet", key=prefix + "no"):
                decisions[i] = None
                st.rerun()
    st.caption("Çalışma kopyası · Yalnızca onayladığınız değişiklikler uygulanır.")
    st.code(revised(value, selected, decisions), language=None, wrap_lines=True)
    if any(v is not None for d in state.values() for v in d.values()):
        st.download_button(
            "Düzeltilen özetleri indir (CSV)",
            approved_csv(groups, state),
            "onaylanan-ozetler.csv",
            mime="text/csv",
            key=key + "csv",
            on_click="ignore",
        )


def single(value, recipients, ai=(), scope="manual"):
    if not value.strip():
        return
    directory = DistrictDirectory(DISTRICT_REFERENCE) if DISTRICT_REFERENCE else None
    found = inspect_summary(value, recipients, ai=ai, directory=directory)
    if not found:
        st.caption("Etkin yazım denetimleri öneri üretmedi.")
        return
    items = [dict(f, summary=value, row=1, document="Özet") for f in found]
    identity = hashlib.sha256(json.dumps([VERSION, items], ensure_ascii=False).encode()).hexdigest()
    editor(items, scope, identity)


def manual(recipients):
    with st.expander("Tek özet yazım denetimi · Excel gerektirmez"):
        value = st.text_area(
            "Önerge özetini yapıştırın",
            max_chars=2000,
            key="proof_input",
            help="Yalnızca özet metnini girin. Özet dış servise gönderilmez.",
        )
        if st.button("Yazımı denetle", disabled=not value.strip()):
            st.session_state["proof_checked"] = value
        if st.session_state.get("proof_checked") == value:
            single(value, recipients)
