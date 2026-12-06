r"""End-to-end smoke test against a running DocMind API.

Run:  .\.venv\Scripts\python.exe smoke_test.py
"""
from __future__ import annotations

import io
import sys
import tempfile
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000/api"
DEMO = {"email": "demo@docmind.app", "password": "demo1234"}
ok = 0
failed: list[str] = []


def check(name: str, condition: bool, extra: str = "") -> None:
    global ok
    if condition:
        ok += 1
        print(f"  PASS  {name}")
    else:
        failed.append(name)
        print(f"  FAIL  {name} {extra}")


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=120)

    health = client.get("/system/health")
    check("health", health.status_code == 200, health.text[:200])

    login = client.post("/auth/login", json=DEMO)
    check("demo login", login.status_code == 200, login.text[:300])
    if login.status_code != 200:
        return 1
    token = login.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"

    me = client.get("/auth/me")
    check("auth/me", me.status_code == 200 and me.json()["email"] == DEMO["email"])

    dash = client.get("/dashboard")
    check("dashboard", dash.status_code == 200, dash.text[:300])
    if dash.status_code == 200:
        data = dash.json()
        check("seeded documents", data["stats"]["documents"] >= 2, str(data["stats"]))
        check("conversion caps", "formats" in data["conversion"])

    docs = client.get("/documents")
    check("list documents", docs.status_code == 200 and docs.json()["total"] >= 2, docs.text[:200])
    doc_id = docs.json()["items"][0]["id"]

    detail = client.get(f"/documents/{doc_id}")
    check("document detail", detail.status_code == 200 and detail.json()["text_preview"])

    # Upload a freshly generated DOCX file.
    from app.services.docx_io import DocxBuilder

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "smoke-upload.docx"
        b = DocxBuilder(font_family="Calibri", base_size=11, footer_source="smoke")
        b.add_title("Smoke Test Document")
        b.add_heading("Overview", 1)
        b.add_paragraph(
            "DocMind converts Word documents to PDF and PDF documents back to Word. "
            "This paragraph exists to verify extraction, indexing and conversion."
        )
        b.add_bullet("First bullet for the smoke test.")
        b.add_bullet("Second bullet for the smoke test.")
        b.add_table([["Metric", "Value"], ["Pages", "1"], ["Words", "42"]])
        b.save(path)
        upload = client.post(
            "/documents/upload",
            files={"file": (path.name, path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"category": "Testing", "tags": "smoke, test"},
        )
        check("upload docx", upload.status_code == 201, upload.text[:400])
        uploaded_id = upload.json()["id"] if upload.status_code == 201 else doc_id
        check(
            "upload processed",
            upload.status_code == 201 and upload.json()["status"] == "processed",
            upload.text[:300],
        )

        # SmartPage: all three modes.
        for mode in ("summary", "complete", "report"):
            gen = client.post(
                "/smartpage/generate",
                json={"document_id": uploaded_id, "options": {"mode": mode}},
            )
            good = gen.status_code == 200 and gen.json().get("outputs", {}).get("pdf")
            check(f"smartpage {mode}", good, gen.text[:400])
            if good:
                body = gen.json()
                pdf_out = body["outputs"]["pdf"]["id"]
                docx_out = body["outputs"]["docx"]["id"]
                dl = client.get(f"/smartpage/outputs/{pdf_out}/download")
                check(
                    f"smartpage {mode} pdf download",
                    dl.status_code == 200 and dl.content.startswith(b"%PDF"),
                )
                dl = client.get(f"/smartpage/outputs/{docx_out}/download")
                check(
                    f"smartpage {mode} docx download",
                    dl.status_code == 200 and dl.content.startswith(b"PK"),
                )
                check(
                    f"smartpage {mode} blocks",
                    len(body.get("blocks", [])) > 0,
                    str(len(body.get("blocks", []))),
                )

        # Editable render.
        render = client.post(
            "/smartpage/render",
            json={
                "document_id": uploaded_id,
                "blocks": [
                    {"type": "title", "text": "Edited SmartPage"},
                    {"type": "paragraph", "text": "Edited in the browser then rendered again."},
                ],
                "options": {"mode": "summary"},
            },
        )
        check("smartpage render", render.status_code == 200, render.text[:300])

        # Conversion DOCX -> PDF
        conv = client.post(
            "/convert",
            files={"file": (path.name, path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"target": "pdf"},
        )
        check("convert docx->pdf", conv.status_code == 200, conv.text[:400])
        pdf_bytes = b""
        if conv.status_code == 200:
            out_id = conv.json()["output"]["id"]
            dl = client.get(f"/convert/outputs/{out_id}/download")
            check("conversion pdf download", dl.status_code == 200 and dl.content.startswith(b"%PDF"))
            pdf_bytes = dl.content

        # Conversion PDF -> DOCX
        if pdf_bytes:
            conv_back = client.post(
                "/convert",
                files={"file": ("smoke.pdf", pdf_bytes, "application/pdf")},
                data={"target": "docx"},
            )
            check("convert pdf->docx", conv_back.status_code == 200, conv_back.text[:400])
            if conv_back.status_code == 200:
                out_id = conv_back.json()["output"]["id"]
                dl = client.get(f"/convert/outputs/{out_id}/download")
                check("conversion docx download", dl.status_code == 200 and dl.content.startswith(b"PK"))

        # Text -> DOCX
        conv = client.post(
            "/convert",
            files={"file": ("notes.txt", b"# Notes\n\nHello from plain text.\n\n- One\n- Two\n", "text/plain")},
            data={"target": "docx"},
        )
        check("convert txt->docx", conv.status_code == 200, conv.text[:300])

        # DOCX -> TXT
        conv = client.post(
            "/convert",
            files={"file": (path.name, path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"target": "txt"},
        )
        check(
            "convert docx->txt",
            conv.status_code == 200,
            conv.text[:300],
        )

    # Chat setup behavior (AI not configured) must be explicit, never fake.
    convo = client.post("/chat/conversations", json={"document_ids": [doc_id]})
    check("create conversation", convo.status_code == 201, convo.text[:300])
    if convo.status_code == 201:
        conv_id = convo.json()["id"]
        msg = client.post(
            f"/chat/conversations/{conv_id}/messages",
            json={"content": "What is this document about?"},
        )
        detail = msg.json().get("detail") if msg.status_code != 200 else None
        check(
            "chat asks for setup",
            msg.status_code == 503 and isinstance(detail, dict) and detail.get("setup_required") is True,
            msg.text[:300],
        )
        rm = client.delete(f"/chat/conversations/{conv_id}")
        check("delete conversation", rm.status_code == 200)

    # Compare (local diff, no AI required).
    docs = client.get("/documents").json()["items"]
    if len(docs) >= 2:
        cmp = client.post(
            "/compare",
            json={"document_a_id": docs[0]["id"], "document_b_id": docs[1]["id"], "include_ai": False},
        )
        check("compare documents", cmp.status_code == 200, cmp.text[:400])

    # Study requires AI.
    study = client.post(
        "/study/generate",
        json={"document_ids": [doc_id], "tool": "notes"},
    )
    detail = study.json().get("detail") if study.status_code != 200 else None
    check(
        "study asks for setup",
        study.status_code == 503 and isinstance(detail, dict) and detail.get("setup_required") is True,
        study.text[:300],
    )

    outputs = client.get("/outputs")
    check("outputs history", outputs.status_code == 200 and len(outputs.json()["items"]) >= 3)

    system = client.get("/system/status")
    check("system status", system.status_code == 200, system.text[:300])

    print(f"\n{ok} passed, {len(failed)} failed")
    if failed:
        print("Failed:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
