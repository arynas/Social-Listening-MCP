"""Private scheduled-alert review widgets."""

import hmac
import os

import streamlit as st

from slmcp.alert_review import PENDING, AlertError, alert_request, render_alert

ALERT_STATE = ("alert_page", "alert_grant", "alert_feedback", "alert_choice")


def settings():
    return tuple(
        os.environ.get(name)
        for name in (
            "SLMCP_ALERT_REVIEW_URL",
            "SLMCP_ALERT_REVIEW_KEY",
            "SLMCP_ALERT_REVIEW_CODE",
        )
    )


def show_alerts(origin, key, reviewer_code):
    if st.button("Kembali ke chat", key="close_alerts"):
        st.session_state.pop("alert_page", None)
        st.rerun()
    st.subheader("Alert terjadwal")
    if not st.session_state.get("alert_grant"):
        with st.form("unlock_alerts", clear_on_submit=True):
            entered = st.text_input("Kode peninjau alert", type="password")
            if st.form_submit_button("Buka antrean alert"):
                if hmac.compare_digest(entered.encode(), reviewer_code.encode()):
                    st.session_state["alert_grant"] = True
                    st.rerun()
                st.error("Akses peninjau ditolak.")
        return

    try:
        inbox = alert_request(origin, key)
    except AlertError:
        st.error("Antrean alert belum tersedia.")
        return
    if not inbox:
        st.info("Antrean alert kosong.")
        return
    views = {row["id"]: row for row in inbox}
    selected = st.selectbox(
        "Pilih alert",
        tuple(views),
        key="alert_choice",
        format_func=lambda case: (
            f"{views[case]['draft']['scope']['topic']} · {views[case]['draft']['kind']} · {case[:8]}"
        ),
    )
    view = views[selected]
    st.text(render_alert(view))
    st.caption(f"Status alert: {view['state']}")
    if feedback := st.session_state.pop("alert_feedback", None):
        if feedback == "saved":
            st.success("Keputusan alert tercatat.")
        else:
            st.error("Keputusan tertahan. Muat ulang untuk memeriksa versi dan status alert.")
    if receipt := view.get("receipt"):
        st.caption(f"Tanda terima simulasi · v{receipt['version']} · {receipt['digest'][:12]}")
    if view["state"] != PENDING:
        return
    binding = f"{selected}-{view['version']}-{view['digest'][:16]}"
    note = f"alert-revision-{binding}"
    st.text_input("Catatan revisi alert", max_chars=300, key=note)

    def decide(operation, case, version, digest):
        try:
            alert_request(
                origin,
                key,
                case,
                decision={
                    "operation": operation,
                    "version": version,
                    "digest": digest,
                    "note": st.session_state.get(note, "") if operation == "changes" else "",
                },
            )
        except AlertError as error:
            st.session_state["alert_feedback"] = error.code
        else:
            st.session_state["alert_feedback"] = "saved"

    for label, op in (
        ("Setujui alert", "approve"),
        ("Tolak alert", "reject"),
        ("Minta revisi alert", "changes"),
    ):
        st.button(
            label,
            key=f"alert-{op}-{binding}",
            on_click=decide,
            args=(op, selected, view["version"], view["digest"]),
        )
