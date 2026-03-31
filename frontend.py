import streamlit as st
import requests
import os

BACKEND = os.getenv("BACKEND_URL", "http://localhost:8000")

st.set_page_config(page_title="IaC Generator", layout="wide")

# ---------------------------------------------------------------------------
# Sidebar navigation
# ---------------------------------------------------------------------------
page = st.sidebar.radio("Navigation", ["Generate", "Approval Queue", "Audit Log"])

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def api_generate(prompt: str, target_type: str) -> dict:
    r = requests.post(f"{BACKEND}/generate", json={"prompt": prompt, "target_type": target_type}, timeout=120)
    r.raise_for_status()
    return r.json()


def api_queue() -> list:
    r = requests.get(f"{BACKEND}/queue", timeout=10)
    r.raise_for_status()
    return r.json()


def api_approve(config_id: str) -> dict:
    r = requests.post(f"{BACKEND}/queue/{config_id}/approve", timeout=10)
    r.raise_for_status()
    return r.json()


def api_reject(config_id: str) -> dict:
    r = requests.post(f"{BACKEND}/queue/{config_id}/reject", timeout=10)
    r.raise_for_status()
    return r.json()


def api_audit() -> list:
    r = requests.get(f"{BACKEND}/audit", timeout=10)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Page: Generate
# ---------------------------------------------------------------------------
if page == "Generate":
    st.title("Generate Infrastructure-as-Code")
    st.markdown("Describe your desired infrastructure in plain English and the LLM will generate validated Terraform or Kubernetes code.")

    target = st.radio("Target", ["terraform", "kubernetes"], horizontal=True)
    prompt = st.text_area("Describe your infrastructure", height=150,
                          placeholder="e.g., Deploy a Redis cluster with 3 replicas and a persistent volume")

    if st.button("Generate", type="primary", disabled=not prompt):
        with st.spinner("Generating and validating (this may take a moment)..."):
            try:
                result = api_generate(prompt, target)
                st.session_state["last_result"] = result
            except requests.exceptions.RequestException as e:
                st.error(f"Backend error: {e}")

    if "last_result" in st.session_state:
        result = st.session_state["last_result"]
        col1, col2 = st.columns([3, 1])

        with col1:
            lang = "hcl" if result["target_type"] == "terraform" else "yaml"
            st.code(result["generated_code"], language=lang)

        with col2:
            if result["validation_status"] == "valid":
                st.success("Validation passed")
                st.info("Added to approval queue")
            else:
                st.error("Validation failed")
                st.text(f"Retries: {result['retry_count']}/{3}")

            if result["validation_errors"]:
                with st.expander("Validation errors"):
                    st.text(result["validation_errors"])

# ---------------------------------------------------------------------------
# Page: Approval Queue
# ---------------------------------------------------------------------------
elif page == "Approval Queue":
    st.title("Approval Queue")
    st.markdown("Review and approve or reject validated IaC configurations.")

    try:
        items = api_queue()
    except requests.exceptions.RequestException as e:
        st.error(f"Could not fetch queue: {e}")
        items = []

    if not items:
        st.info("No configurations pending review.")
    else:
        for item in items:
            with st.expander(f"[{item['target_type'].upper()}] {item['prompt'][:100]}"):
                st.markdown(f"**Prompt:** {item['prompt']}")
                st.markdown(f"**Created:** {item['created_at']}")
                st.markdown(f"**Retries:** {item['retry_count']}")
                lang = "hcl" if item["target_type"] == "terraform" else "yaml"
                st.code(item["generated_code"], language=lang)

                col_a, col_r = st.columns(2)
                with col_a:
                    if st.button("Approve", key=f"approve_{item['id']}", type="primary"):
                        api_approve(item["id"])
                        st.rerun()
                with col_r:
                    if st.button("Reject", key=f"reject_{item['id']}"):
                        api_reject(item["id"])
                        st.rerun()

# ---------------------------------------------------------------------------
# Page: Audit Log
# ---------------------------------------------------------------------------
elif page == "Audit Log":
    st.title("Audit Log")
    st.markdown("Full history of all generated IaC configurations.")

    try:
        items = api_audit()
    except requests.exceptions.RequestException as e:
        st.error(f"Could not fetch audit log: {e}")
        items = []

    if not items:
        st.info("No configurations generated yet.")
    else:
        for item in items:
            status_icon = {"approved": "🟢", "rejected": "🔴", "pending_review": "🟡"}.get(item["approval_status"], "⚪")
            valid_icon = "✅" if item["validation_status"] == "valid" else "❌"

            with st.expander(f"{status_icon} {valid_icon} [{item['target_type'].upper()}] {item['prompt'][:80]}"):
                st.markdown(f"**Prompt:** {item['prompt']}")
                st.markdown(f"**Created:** {item['created_at']}")
                st.markdown(f"**Validation:** {item['validation_status']} | **Approval:** {item['approval_status']} | **Retries:** {item['retry_count']}")
                if item["validation_errors"]:
                    st.warning(f"Errors: {item['validation_errors']}")
                lang = "hcl" if item["target_type"] == "terraform" else "yaml"
                st.code(item["generated_code"], language=lang)
