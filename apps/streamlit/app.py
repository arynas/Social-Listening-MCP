"""Streamlit demo for Social Listening MCP: one chat, tools switched on inside the chat.

Run from the repository root:  streamlit run apps/streamlit/app.py --server.address 127.0.0.1
It needs the MCP server (port 8769), the final review service (port 8771) and an
OpenAI-compatible model endpoint. See apps/streamlit/README.md.
"""

import json
import os
import secrets
import time
from datetime import date

import streamlit as st
from agent import (
    TOOL_GROUPS,
    AgentError,
    download,
    group_tools,
    load_settings,
    mcp_caller,
    openai_chat,
    parse_json,
    routed_caller,
    run_turn,
)
from alerts import ALERT_STATE, show_alerts
from alerts import settings as alert_settings
from answers import data_answer
from protected_reports import ACCESS_ERRORS, attachment_html, report_headers, report_request
from sources import SourceConfigError, load_sources, unlock_sources, visible_sources
from streamlit.components.v1 import html as frame_html
from theme import ThemeError, header_html, load_theme, welcome_html

from slmcp.analyst import PilotError
from slmcp.orchestrator import review_frozen_brief
from slmcp.recap import resolve_period

FINAL_REVIEW_SHORTCUT = "Status final review"
SHORTCUTS = {
    "Tanya data": ("Social Listening",
                   "Berapa jumlah berita tentang banjir dari 1 sampai 14 Oktober 2026, "
                   "dan bagaimana sentimennya?"),
    "Laporan": ("Krakatau reports",
                "Buatkan laporan berita tentang Krakatau dari 1 sampai 14 September 2026."),
    FINAL_REVIEW_SHORTCUT: ("Final review",
                            "Bagaimana status final review laporan e4753a09d6b24a94a7682456f5d94c66? "
                            "Versi mana yang disetujui dan apakah sudah dikirim?"),
}

try:
    THEME = load_theme(os.environ.get("SLMCP_THEME_DIR"))
    THEME_ERROR = None
except ThemeError as error:
    THEME, THEME_ERROR = load_theme(None), str(error)
st.set_page_config(page_title=THEME["page_title"], page_icon=THEME["logo_uri"] or "📰", layout="wide",
                   initial_sidebar_state=THEME["sidebar"])
if THEME["css"]:
    st.markdown(f"<style>{THEME['css']}</style>", unsafe_allow_html=True)
if THEME_ERROR:
    st.warning(f"Theme not loaded: {THEME_ERROR}")
settings = load_settings()
source_config = os.environ.get("SLMCP_SOURCES_CONFIG")
try:
    sources = load_sources(settings.mcp_url, source_config)
except SourceConfigError as error:
    sources = load_sources(settings.mcp_url)
    source_config = None
    st.error(str(error))
for label in TOOL_GROUPS:
    st.session_state.setdefault(f"tool:{label}", False)


def clear_chat():
    st.session_state["chat"] = {"history": [], "turns": []}
    st.session_state["downloads"] = {}
    st.session_state.pop("pending", None)
    st.session_state.pop("pending_private_report", None)
    st.session_state.pop("report_owner", None)
    st.session_state.pop("private_report", None)
    st.session_state.pop("private_review_empty", None)
    for key in ALERT_STATE:
        st.session_state.pop(key, None)


with st.sidebar:
    st.header("Pengaturan")
    labels = [profile.label for profile in settings.profiles]
    profile = settings.profiles[labels.index(st.selectbox("Model", labels))]
    st.caption(f"Model ID: `{profile.model}` · temperature 0"
               + (" · thinking off" if profile.thinking_off else ""))
    if st.button("Chat baru", use_container_width=True):
        clear_chat()
        st.session_state.pop("source_grants", None)
        st.session_state.pop("source_choice", None)
        st.session_state.pop("active_source", None)
        st.rerun()
    grants = st.session_state.get("source_grants", ())
    choices = visible_sources(sources, grants)
    source = choices["default"]
    if source_config:
        if len(choices) < len(sources):
            with st.form("source_unlock", clear_on_submit=True):
                code = st.text_input("Kode akses sumber data", type="password")
                if st.form_submit_button("Buka akses"):
                    if matches := unlock_sources(sources, code):
                        st.session_state["source_grants"] = (*grants, *matches)
                        st.rerun()
                    st.error("Kode akses tidak valid.")
        if st.session_state.get("source_choice") not in choices:
            st.session_state.pop("source_choice", None)
        key = st.selectbox("Sumber data", list(choices), format_func=lambda key: choices[key].label,
                           key="source_choice")
        source = choices[key]
    st.divider()
    if source.access_code_env is None:
        st.caption(f"Data dan laporan: `{settings.mcp_url}`  \nFinal review: `{settings.review_mcp_url}`")
    st.caption("Angka dihitung oleh tool di server, bukan oleh model. Setiap panggilan tool ditampilkan "
               "dengan argumen dan data mentahnya di samping jawaban.")

if st.session_state.get("active_source", "default") != source.key:
    clear_chat()
st.session_state["active_source"] = source.key
chat_state = st.session_state.setdefault("chat", {"history": [], "turns": []})
downloads = st.session_state.setdefault("downloads", {})
groups_for_source = TOOL_GROUPS if source.access_code_env is None else ("Social Listening",)
source_today = source.reference_date() if source_config else None
report_key = os.environ.get(source.report_access_env) if source.report_access_env else None
private_headers = None
if report_key:
    groups_for_source = ("Social Listening", "Krakatau reports")
    if "report_owner" not in st.session_state:
        st.session_state["report_owner"] = secrets.token_hex(32)
    private_headers = report_headers(report_key, st.session_state["report_owner"])


@st.cache_data(ttl=60, show_spinner=False)
def specs_for(groups, data_url, review_url):
    return group_tools(groups, {"data": data_url, "review": review_url})


def active_groups():
    return tuple(label for label in groups_for_source if st.session_state[f"tool:{label}"])


def fetch(url):
    if url not in downloads:
        downloads[url] = download(url)
    return downloads[url]


def show_report_actions(turn_index, step):
    result = step.get("result") or {}
    if private_headers and result.get("report_id") and not result.get("error"):
        if st.button("Buka halaman persetujuan", key=f"private-report-{turn_index}-{result['report_id']}"):
            st.session_state["private_report"] = result["report_id"]
            st.rerun()
    if result.get("approval_url"):
        summary = result.get("summary") or {}
        peak = summary.get("peak") or {}
        if summary:
            st.markdown(f"**{summary.get('total')}** judul · puncak **{peak.get('count')}** "
                        f"pada {peak.get('at')}")
        cols = st.columns(2)
        cols[0].link_button("Buka halaman persetujuan", result["approval_url"], use_container_width=True)
        if cols[1].button("Cek status laporan", key=f"status-{turn_index}", use_container_width=True):
            check_status(result["report_id"])
    if isinstance(result.get("downloads"), dict):
        for column, (ext, url) in zip(st.columns(2), result["downloads"].items(), strict=False):
            try:
                column.download_button(f"Unduh {ext.upper()}", fetch(url), file_name=f"report.{ext}",
                                       key=f"dl-{turn_index}-{ext}", use_container_width=True)
            except (AgentError, OSError) as error:
                column.error(f"{ext.upper()}: {type(error).__name__}")


def show_private_report(report_id):
    if st.button("Kembali ke chat"):
        st.session_state.pop("private_report", None)
        st.rerun()
    st.header("Persetujuan laporan")
    try:
        view = report_request(source.mcp_url, report_id, private_headers)
    except ACCESS_ERRORS:
        st.error("Laporan tidak tersedia untuk sesi ini.")
        return
    query, status = view["query"], view["status"]
    st.text(f"{query['keyword']} · {query['start_date']} sampai {query['end_date']} (WIB)")
    st.text(f"Sumber · {query['snapshot']}")
    noun = "postingan" if query.get("source") == "social" else "judul"
    if summary := view.get("summary"):
        st.text(f"{summary['total']} {noun}")
        if peak := summary.get("peak"):
            st.text(f"Puncak {peak['count']} {noun} pada {peak['at']}")
    for item in view["outline"]:
        st.text(item)
    for warning in view["warnings"]:
        st.text(warning)
    if status in {"awaiting_approval", "failed"}:
        retry = status == "failed"
        if retry:
            st.error("Render atau pemeriksaan laporan gagal.")
        if st.button("Ulangi render" if retry else "Setujui outline dan render", type="primary"):
            try:
                report_request(source.mcp_url, report_id, private_headers, approve=True, retry=retry)
            except ACCESS_ERRORS:
                st.error("Persetujuan tidak dapat dikirim.")
            else:
                st.rerun()
    elif status == "ready":
        st.success("Laporan lulus pemeriksaan.")
        for column, ext in zip(st.columns(2), view["formats"], strict=True):
            with column:
                if st.button(f"Siapkan {ext.upper()}"):
                    filename = f"report.{ext}"
                    try:
                        data = report_request(source.mcp_url, report_id, private_headers, filename=filename)
                    except ACCESS_ERRORS:
                        st.error("Berkas tidak tersedia untuk sesi ini.")
                    else:
                        frame_html(attachment_html(filename, data), height=44)
        show_private_final_review(report_id)
    else:
        st.info("Sedang diproses.")
        st.button("Cek status laporan")


def show_private_final_review(report_id):
    st.subheader("Persetujuan final")
    try:
        view = report_request(source.mcp_url, report_id, private_headers, final_review=True)
    except ACCESS_ERRORS:
        st.error("Review final tidak tersedia untuk sesi ini.")
        return
    state = view["state"]
    receipt = view.get("receipt")
    if receipt:
        st.success(f"Versi {receipt['version']} disetujui. Tanda terima simulasi tercatat.")
        st.caption(receipt["at"])
    else:
        st.info("Pengiriman simulasi tertahan.")
    if state == "review_required":
        if st.button("Jalankan review final", type="primary"):
            try:
                chat = openai_chat(profile)

                def review_chat(messages):
                    content = chat(messages, []).get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise PilotError("Model tidak mengembalikan teks review.")
                    return content

                with st.spinner("Menganalisis dan memeriksa laporan …"):
                    drafts = review_frozen_brief(view["evidence"], review_chat, profile.model)
                    report_request(source.mcp_url, report_id, private_headers, final_review=True, decision={
                        "operation": "publish", "fingerprint": view["fingerprint"], "drafts": drafts,
                    })
            except AgentError as error:
                st.error(str(error))
            except ACCESS_ERRORS:
                st.error("Review belum lulus atau versi laporan berubah. Pengiriman tetap tertahan.")
            else:
                st.rerun()
        return
    brief = view["analysis"]
    st.caption(f"Versi {view['version']} · {brief['model'] or 'Catatan cakupan data'}")
    st.code(view["digest"], language=None)
    for finding in brief["findings"]:
        st.text(f"{finding['text']} [{', '.join(finding['evidence'])}]")
    if state == "rejected":
        st.warning("Versi ini ditolak. Buat laporan baru untuk mengajukan review kembali.")
    if state != "awaiting_final_approval":
        return
    approve, reject = st.columns(2)
    choices = ((approve, "Setujui final", "approve"), (reject, "Tolak final", "reject"))
    for column, label, operation in choices:
        if column.button(label, key=f"{report_id}:{view['digest']}:{operation}"):
            try:
                report_request(source.mcp_url, report_id, private_headers, final_review=True, decision={
                    "operation": operation, "version": view["version"], "digest": view["digest"],
                })
            except ACCESS_ERRORS:
                st.error("Keputusan tidak dapat dicatat untuk versi ini. Muat ulang status laporan.")
            else:
                st.rerun()


def show_review_card(step):
    result = step.get("result")
    if not isinstance(result, dict) or "state" not in result:
        return
    receipt = result.get("receipt")
    st.markdown(f"**Status:** `{result.get('state', '?')}` · **Versi:** {result.get('version', '?')} · "
                f"**Pengiriman:** {'simulasi' if receipt else 'belum'}")
    if receipt:
        st.caption(f"Pengiriman simulasi untuk versi {receipt.get('version')} pada {receipt.get('at')}. "
                   "Tidak ada pengiriman nyata.")
    if result.get("review_url"):
        st.link_button("Buka halaman review versi ini", result["review_url"])


def show_tool_panel(turn_index, steps):
    for step in steps:
        with st.container(border=True):
            st.markdown(f"🔧 **{step['name']}**" + ("  ·  ⚠️ error" if step.get("error") else ""))
            st.caption("Argumen dari tombol" if step.get("by_button") else "Argumen dari model")
            st.json(step.get("arguments") or {})
            st.caption("Data mentah dari tool")
            if step.get("result") is not None:
                st.json(step["result"], expanded=1)
            else:
                st.code(step.get("raw") or step.get("error") or "", language="text")
            if step["name"] in ("build_report", "report_status"):
                show_report_actions(turn_index, step)
            if step["name"] == "get_analyst_final_review":
                show_review_card(step)


def show_turn(index, turn):
    with st.chat_message("user"):
        st.markdown(turn["question"])
    with st.chat_message("assistant"):
        if turn["steps"]:
            answer, panel = st.columns([3, 2], gap="medium")
            with panel:
                show_tool_panel(index, turn["steps"])
        else:
            answer = st.container()
        with answer:
            st.markdown(turn["answer"] or "_(tidak ada teks jawaban)_")
            tools = ", ".join(turn["groups"]) if turn["groups"] else "tools mati"
            st.caption(f"{len(turn['steps'])} panggilan tool · {turn['seconds']:.0f} detik · "
                       f"{turn['model']} · {tools}")


def check_status(report_id):
    if "Krakatau reports" not in groups_for_source:
        return
    _, route = specs_for(("Krakatau reports",), source.mcp_url, settings.review_mcp_url)
    try:
        text, _ = routed_caller(route)("report_status", {"report_id": report_id})
    except AgentError as error:
        st.error(str(error))
        return
    result = json.loads(text)
    chat_state["turns"].append({
        "question": "Cek status laporan", "answer": f"Status laporan: **{result.get('status')}**",
        "steps": [{"name": "report_status", "arguments": {"report_id": report_id}, "result": result,
                   "raw": text, "error": None, "by_button": True}],
        "seconds": 0, "model": "tanpa model", "groups": ["Krakatau reports"]})
    st.rerun()


def build_private_pilot():
    start, end, _ = resolve_period("minggu lalu", None, None, date.fromisoformat(source_today))
    question = f"Buatkan laporan berita tentang Krakatau minggu lalu ({start} sampai {end}, WIB)."
    arguments = {"keyword": "Krakatau", "dates": {"start": start, "end": end}, "template": "news-pilot"}
    started = time.monotonic()
    with st.chat_message("user"):
        st.markdown(question)
    with st.chat_message("assistant"), st.spinner("Menyiapkan outline laporan…"):
        try:
            raw, failed = mcp_caller(source.mcp_url, headers=private_headers)("build_report", arguments)
        except AgentError as error:
            st.error(str(error))
            return
        result = parse_json(raw)
        if failed or not isinstance(result, dict) or not result.get("report_id") or result.get("error"):
            message = result.get("error") if isinstance(result, dict) else None
            st.error(message or "Outline laporan belum tersedia.")
            return

    answer = "Outline siap. Buka halaman persetujuan untuk memeriksa laporan dan memulai render."
    chat_state["history"].extend([
        {"role": "user", "content": question},
        {"role": "assistant", "content": f"{answer} ID laporan {result['report_id']}."},
    ])
    chat_state["turns"].append({
        "question": question, "answer": answer,
        "steps": [{"name": "build_report", "arguments": arguments, "raw": raw, "result": result,
                   "error": None, "by_button": True}],
        "seconds": time.monotonic() - started, "model": "tanpa model", "groups": ["Krakatau reports"],
    })
    st.rerun()


def ask(question):
    groups = active_groups()
    started = time.monotonic()
    with st.chat_message("user"):
        st.markdown(question)
    with st.chat_message("assistant"), st.spinner("Model sedang bekerja…"):
        try:
            tools, route = specs_for(groups, source.mcp_url, settings.review_mcp_url) if groups else ([], {})
            caller = (routed_caller(route, make_caller=lambda url: mcp_caller(url, headers=private_headers))
                      if private_headers else routed_caller(route))
            new, steps, answer = run_turn(chat_state["history"], question, openai_chat(profile),
                                          caller, tools, source_today=source_today)
        except AgentError as error:
            st.error(str(error))
            return
    if grounded := data_answer(steps):
        answer = grounded
        new[-1]["content"] = grounded
    chat_state["history"].extend(new)
    chat_state["turns"].append({"question": question, "steps": steps, "answer": answer,
                                "groups": list(groups), "seconds": time.monotonic() - started,
                                "model": profile.label})
    st.rerun()


st.markdown(header_html(THEME), unsafe_allow_html=True)
if source_config:
    st.caption(f"Sumber data · {source.label} · tanggal acuan {source_today} WIB")
if private_headers and all(alert_connection := alert_settings()):
    if st.session_state.get("alert_page"):
        show_alerts(*alert_connection)
        st.stop()
    if st.button("Alert terjadwal", key="open_alerts"):
        st.session_state["alert_page"] = True
        st.rerun()
if private_headers and st.session_state.get("private_report"):
    show_private_report(st.session_state["private_report"])
    st.stop()
shortcuts = [label for label, (group, _) in SHORTCUTS.items() if group in groups_for_source]
if private_headers:
    shortcuts.append(FINAL_REVIEW_SHORTCUT)
bar = st.columns(1 + len(shortcuts), vertical_alignment="center")
with bar[0].popover("➕ Tools", use_container_width=True):
    st.caption("Nyalakan tool untuk chat ini")
    for label in groups_for_source:
        _, names = TOOL_GROUPS[label]
        st.toggle(label, key=f"tool:{label}", help=", ".join(names))


def shortcut(label):
    """Open an owned review or queue a tool question before the next rerun."""
    if label == FINAL_REVIEW_SHORTCUT and private_headers:
        for turn in reversed(chat_state["turns"]):
            for step in reversed(turn["steps"]):
                result = step.get("result")
                if (step["name"] == "build_report" and isinstance(result, dict)
                        and result.get("report_id") and not (step.get("error") or result.get("error"))):
                    st.session_state["private_report"] = result["report_id"]
                    return
        st.session_state["private_review_empty"] = True
        return
    group, question = SHORTCUTS[label]
    if label == "Tanya data" and source.access_code_env is not None:
        question = "Berapa jumlah berita tentang banjir minggu lalu, dan bagaimana sentimennya?"
    st.session_state[f"tool:{group}"] = True
    if label == "Laporan" and private_headers:
        st.session_state["pending_private_report"] = True
        return
    st.session_state["pending"] = question


for column, label in zip(bar[1:], shortcuts, strict=True):
    help_text = ("Buka review laporan terbaru di chat ini."
                 if private_headers and label == FINAL_REVIEW_SHORTCUT else None)
    column.button(label, use_container_width=True, on_click=shortcut, args=(label,), help=help_text)
if st.session_state.pop("private_review_empty", False):
    st.info("Belum ada laporan di chat ini. Buat laporan untuk melihat status review final.")
pending = st.session_state.pop("pending", None)
pending_private_report = st.session_state.pop("pending_private_report", False)
on = active_groups()
st.caption("Tools aktif: " + (", ".join(on) if on else "tidak ada (chatbot biasa)"))

welcome = st.empty()  # filled below only when nothing has been asked yet
for index, turn in enumerate(chat_state["turns"]):
    show_turn(index, turn)

typed = st.chat_input("Tanya tentang data berita…")
if not chat_state["turns"] and not (pending or typed or pending_private_report):
    welcome.markdown(welcome_html(THEME), unsafe_allow_html=True)
if pending_private_report and private_headers:
    build_private_pilot()
elif pending or typed:
    ask(pending or typed)
