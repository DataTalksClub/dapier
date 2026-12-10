"""dropbox_upload skip_existing: a path 409 is already-archived, not a failure."""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

import plugins.dropbox.plugin  # noqa: F401
from plugins.dropbox.runners.dropbox import run_dropbox_upload


class FakeTransport:
    def __init__(self, status=200, body=b'{"path_display": "/Invoices/x"}'):
        self.status = status
        self.body = body
        self.calls = []

    def __call__(self, method, url, *, headers, body, timeout=15):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        return self.status, self.body


CONNECTION = {"connection_id": "dropbox", "provider": "dropbox", "status": "connected"}
EVENT = {
    "data": {
        "attachments": [{
            "filename": "invoice.pdf",
            "s3": {"bucket": "mail", "key": "msg/invoice.pdf"},
        }],
    },
}


def run(transport, action=None, event=None):
    action = action or {"type": "dropbox_upload", "connection_id": "dropbox",
                        "folder": "/Invoices"}
    with patch("plugins.dropbox.runners.dropbox._dropbox_connection",
               return_value=dict(CONNECTION)), \
         patch("src.dapier.connections.tokens.get_access_token",
               return_value=("token-123", {})), \
         patch("src.dapier.engine.actions.base._s3_body", return_value=b"pdf-bytes"):
        return run_dropbox_upload(action, event or deepcopy(EVENT), transport=transport)


class SkipExistingTests(unittest.TestCase):
    def test_path_conflict_returns_already_exists(self):
        transport = FakeTransport(
            status=409,
            body=b'{"error": {".tag": "path", "path": {".tag": "conflict"}}}')
        output = run(transport, {"type": "dropbox_upload", "connection_id": "dropbox",
                                 "folder": "/Invoices", "skip_existing": True})
        self.assertEqual(output, {
            "uploaded": ["/Invoices/invoice.pdf"], "already_exists": True})
        self.assertEqual(len(transport.calls), 1)

    def test_path_conflict_without_the_flag_still_raises(self):
        transport = FakeTransport(
            status=409,
            body=b'{"error": {".tag": "path", "path": {".tag": "conflict"}}}')
        with self.assertRaises(RuntimeError) as caught:
            run(transport)
        self.assertIn("HTTP 409", str(caught.exception))
        self.assertIn("path/conflict", str(caught.exception))

    def test_new_upload_is_not_already_there(self):
        output = run(FakeTransport())
        self.assertEqual(output["already_exists"], False)

    def test_registry_lists_skip_existing(self):
        from src.dapier.connectors import registry
        spec = registry.ACTIONS["dropbox_upload"]
        self.assertIn("skip_existing", spec.optional)
        keys = [field["key"] for field in spec.fields]
        self.assertIn("skip_existing", keys)


def run_step_source(transport, action, steps):
    with patch("plugins.dropbox.runners.dropbox._dropbox_connection",
               return_value=dict(CONNECTION)), \
         patch("src.dapier.connections.tokens.get_access_token",
               return_value=("token-123", {})), \
         patch("src.dapier.engine.actions.base._s3_body", return_value=b"merged-pdf-bytes"):
        return run_dropbox_upload(action, deepcopy(EVENT), transport=transport, steps=steps)


STEP_OUTPUT = {"output": {"output": {"bucket": "artifacts",
                                     "key": "invoice-document/ev.pdf",
                                     "filename": "merged.pdf", "merged": True}}}


class StepSourceTests(unittest.TestCase):
    ACTION = {"type": "dropbox_upload", "connection_id": "dropbox", "source": "step",
              "step": "route.then.make-document", "folder": "/Invoices"}

    def test_step_source_uploads_the_referenced_document(self):
        transport = FakeTransport()
        output = run_step_source(transport, dict(self.ACTION, filename="archived.pdf"),
                                 {"route.then.make-document": STEP_OUTPUT})
        self.assertEqual(output, {"uploaded": ["/Invoices/x"], "already_exists": False})
        self.assertEqual(transport.calls[0]["body"], b"merged-pdf-bytes")
        api_arg = json.loads(transport.calls[0]["headers"]["dropbox-api-arg"])
        self.assertEqual(api_arg["path"], "/Invoices/archived.pdf")

    def test_step_source_falls_back_to_the_document_filename(self):
        transport = FakeTransport()
        output = run_step_source(transport, dict(self.ACTION),
                                 {"route.then.make-document": STEP_OUTPUT})
        api_arg = json.loads(transport.calls[0]["headers"]["dropbox-api-arg"])
        self.assertEqual(api_arg["path"], "/Invoices/merged.pdf")

    def test_step_source_needs_a_recorded_step(self):
        with self.assertRaises(ValueError) as caught:
            run_step_source(FakeTransport(), dict(self.ACTION), {})
        self.assertIn("does not reference a stored file", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            run_step_source(FakeTransport(), dict(self.ACTION, step=""), {})
        self.assertIn("needs step", str(caught.exception))

    def test_registry_lists_step_source(self):
        from src.dapier.connectors import registry

        spec = registry.ACTIONS["dropbox_upload"]
        self.assertIn("step", spec.optional)
        keys = [field["key"] for field in spec.fields]
        self.assertIn("step", keys)
        source = next(field for field in spec.fields if field["key"] == "source")
        self.assertIn("step", source["options"])


class ContentSourceTests(unittest.TestCase):
    """`source: content`: text the workflow rendered itself, uploaded as
    the named file — generated instructions, with no mail behind them."""
    ACTION = {"type": "dropbox_upload", "connection_id": "dropbox", "source": "content",
              "filename": "edit-instructions.md", "content": "# {trigger.subject}\n",
              "folder": "/work/aishl-workshops/2026-12-10-freestyle-workshop",
              "overwrite": True}
    EVENT = {"data": {"subject": "Freestyle Workshop"}}

    def run_content(self, transport, action=None, event=None, steps=None):
        with patch("plugins.dropbox.runners.dropbox._dropbox_connection",
                   return_value=dict(CONNECTION)), \
             patch("src.dapier.connections.tokens.get_access_token",
                   return_value=("token-123", {})), \
             patch("src.dapier.engine.actions.base._s3_body") as s3_body:
            output = run_dropbox_upload(action or dict(self.ACTION),
                                        deepcopy(event or self.EVENT),
                                        transport=transport, steps=steps)
        s3_body.assert_not_called()
        return output

    def test_renders_the_text_and_uploads_it_under_the_named_file(self):
        class EchoTransport(FakeTransport):
            """Dropbox answers with the path it was asked to write."""

            def __call__(self, method, url, *, headers, body, timeout=15):
                status, _ = super().__call__(method, url, headers=headers, body=body,
                                             timeout=timeout)
                return status, json.dumps(
                    {"path_display": json.loads(headers["dropbox-api-arg"])["path"]}).encode()

        transport = EchoTransport()

        output = self.run_content(transport)

        self.assertEqual(output, {
            "uploaded": ["/work/aishl-workshops/2026-12-10-freestyle-workshop/edit-instructions.md"],
            "already_exists": False})
        self.assertEqual(transport.calls[0]["body"], b"# Freestyle Workshop\n")
        api_arg = json.loads(transport.calls[0]["headers"]["dropbox-api-arg"])
        self.assertEqual(api_arg["path"],
                         "/work/aishl-workshops/2026-12-10-freestyle-workshop/edit-instructions.md")
        self.assertEqual(api_arg["mode"], "overwrite")

    def test_renders_against_earlier_steps_and_keeps_unicode(self):
        transport = FakeTransport()
        steps = {"instructions": {"status": "completed",
                                  "output": {"result": {"document": "Entfernen — Warten"}}}}
        action = dict(self.ACTION, content="{steps.instructions.output.result.document}\n")

        self.run_content(transport, action, steps=steps)

        self.assertEqual(transport.calls[0]["body"], "Entfernen — Warten\n".encode("utf-8"))

    def test_content_source_needs_a_filename_and_content(self):
        for missing in ("filename", "content"):
            with self.assertRaises(ValueError) as caught:
                self.run_content(FakeTransport(), {k: v for k, v in self.ACTION.items() if k != missing})
            self.assertIn(f"needs {missing}", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            self.run_content(FakeTransport(), dict(self.ACTION, content="  \n"))
        self.assertIn("needs content", str(caught.exception))

    def test_registry_lists_content_source(self):
        from src.dapier.connectors import registry

        spec = registry.ACTIONS["dropbox_upload"]
        self.assertIn("content", spec.optional)
        keys = [field["key"] for field in spec.fields]
        self.assertIn("content", keys)
        source = next(field for field in spec.fields if field["key"] == "source")
        self.assertIn("content", source["options"])


class CreateFolderTests(unittest.TestCase):
    def test_exact_folder_conflict_is_the_only_success_with_exist_ok(self):
        from plugins.dropbox.runners.dropbox import run_dropbox_create_folder

        path = "/work/workshop"
        action = {"connection_id": "dropbox", "path": path, "exist_ok": True}
        for tag in ("folder", "file", "file_ancestor"):
            with self.subTest(tag=tag):
                body = json.dumps({"error": {".tag": "path", "path": {
                    ".tag": "conflict", "conflict": {".tag": tag}}}}).encode()
                transport = FakeTransport(status=409, body=body)
                with patch("plugins.dropbox.runners.dropbox._dropbox_connection",
                           return_value=dict(CONNECTION)), \
                     patch("src.dapier.connections.tokens.get_access_token",
                           return_value=("token-123", {})):
                    if tag == "folder":
                        result = run_dropbox_create_folder(action, EVENT, transport=transport)
                        self.assertEqual(result["folder"], path)
                    else:
                        with self.assertRaisesRegex(RuntimeError, f"path/conflict/{tag}"):
                            run_dropbox_create_folder(action, EVENT, transport=transport)
                self.assertEqual(json.loads(transport.calls[0]["body"]),
                                 {"path": path, "autorename": False})
