import argparse
import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import notion_todo_workflow as workflow


SOURCE_DB = "SRC_DB"
TARGET_DB = "TGT_DB"
LEDGER_DB = "LEDGER_DB"
SOURCE_ID = "SRC_PAGE"
TARGET_ID = "TGT_PAGE"
RESEARCH_ARCHIVE_DB = "ARCH_RESEARCH"
WRITING_ARCHIVE_DB = "ARCH_WRITING"
ADMIN_ARCHIVE_DB = "ARCH_ADMIN"
RESEARCH_PROJECT_ID = "PROJ_RESEARCH"
WRITING_PROJECT_ID = "PROJ_WRITING"
ADMIN_PROJECT_ID = "PROJ_ADMIN"
ARCHIVE_TABLES_PAGE_ID = "ARCHIVE_TABLES"


def rich_text(value):
    return {"type": "rich_text", "rich_text": [{"plain_text": str(value)}]}


def select(value):
    return {"type": "select", "select": {"name": value}}


def status(value):
    return {"type": "status", "status": None if value is None else {"name": value}}


def url(value):
    return {"type": "url", "url": value}


def number(value):
    return {"type": "number", "number": value}


def relation(*page_ids):
    return {"type": "relation", "relation": [{"id": page_id} for page_id in page_ids]}


def ledger_page(*, operation_id="op-1", source_id=SOURCE_ID, target_id=TARGET_ID, action="moved"):
    return {
        "id": "ledger-page-id",
        "url": "https://example.invalid/notion/ledger-page-id",
        "properties": {
            "action": select(action),
            "session_id": rich_text("session-1"),
            "operation_id": rich_text(operation_id),
            "source": url(f"https://example.invalid/notion/{source_id}"),
            "target": url(f"https://example.invalid/notion/{target_id}"),
            "category": rich_text("alpha"),
            "batch": rich_text("1"),
            "number": number(1),
        },
    }


def page(page_id, database_id):
    props = {
        "完成": {"type": "checkbox", "checkbox": True},
        "Name": {"type": "title", "title": [{"plain_text": "moved item"}]},
        "收获": rich_text(""),
        "改进": rich_text(""),
    }
    if database_id == SOURCE_DB:
        props["category"] = rich_text("alpha")
    return {
        "id": page_id,
        "archived": False,
        "created_time": "2026-07-01T00:00:00Z",
        "last_edited_time": "2026-07-02T03:04:05Z",
        "parent": {"type": "database_id", "database_id": database_id},
        "properties": props,
    }


def source_row(page_id, *, name, category="alpha", done=True, learnings="", improvements=""):
    return {
        "id": page_id,
        "url": f"https://example.invalid/notion/{page_id}",
        "created_time": "2026-07-01T00:00:00Z",
        "last_edited_time": "2026-07-02T03:04:05Z",
        "archived": False,
        "parent": {"type": "database_id", "database_id": SOURCE_DB},
        "properties": {
            "完成": {"type": "checkbox", "checkbox": done},
            "Name": {"type": "title", "title": [{"plain_text": name}]},
            "category": rich_text(category),
            "收获": rich_text(learnings),
            "改进": rich_text(improvements),
        },
    }


def real_source_row(page_id, *, name, categories, done=True, learnings="", improvements=""):
    row = source_row(page_id, name=name, done=done, learnings=learnings, improvements=improvements)
    row["properties"]["category"] = relation(*categories)
    return row


def real_status_source_row(page_id, *, name, category, done=True, learnings="", improvements=""):
    row = source_row(page_id, name=name, done=done, learnings=learnings, improvements=improvements)
    row["properties"]["category"] = status(category)
    return row


def archive_row(page_id, *, name, learnings="", improvements=""):
    return {
        "id": page_id,
        "url": f"https://example.invalid/notion/{page_id}",
        "created_time": "2026-07-01T00:00:00Z",
        "archived": False,
        "parent": {"type": "database_id", "database_id": TARGET_DB},
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": name}]},
            "收获": rich_text(learnings),
            "改进": rich_text(improvements),
        },
    }


def english_config():
    cfg = config()
    cfg["field_mapping"] = {
        "task": "Task",
        "done": "Done",
        "category": "Category",
        "takeaway": "Takeaway",
        "improvement": "Improvement",
    }
    return cfg


def english_source_row(page_id, *, name, category="example-category", done=True, takeaway="", improvement=""):
    return {
        "id": page_id,
        "url": f"https://example.invalid/notion/{page_id}",
        "created_time": "2026-07-01T00:00:00Z",
        "archived": False,
        "parent": {"type": "database_id", "database_id": SOURCE_DB},
        "properties": {
            "Done": {"type": "checkbox", "checkbox": done},
            "Task": {"type": "title", "title": [{"plain_text": name}]},
            "Category": rich_text(category),
            "Takeaway": rich_text(takeaway),
            "Improvement": rich_text(improvement),
        },
    }


def real_archive_row(page_id, *, name, categories, learnings="", improvements=""):
    row = archive_row(page_id, name=name, learnings=learnings, improvements=improvements)
    row["properties"]["项目清单"] = relation(*categories)
    return row


class FakeClient:
    def __init__(self, ledger_results):
        self.ledger_results = ledger_results
        self.cache_path = Path(tempfile.gettempdir()) / f"todo-test-fake-cache-{uuid.uuid4().hex}.json"
        self.archive_calls = []
        self.created_archive_rows = []
        self.safety_log_rows = []
        self.ledger_updates = []
        self.undo_rows = []

    def query_database(self, database_id, start_cursor=None, page_size=100):
        self.queried_database_id = database_id
        self.queried_page_size = page_size
        return {"results": self.ledger_results, "has_more": False}

    def retrieve_page(self, page_id):
        compact = workflow.notion_id(page_id)
        if compact == SOURCE_ID:
            return page(SOURCE_ID, SOURCE_DB)
        if compact == TARGET_ID:
            return page(TARGET_ID, TARGET_DB)
        if compact.startswith(RESEARCH_ARCHIVE_DB):
            return page(compact, RESEARCH_ARCHIVE_DB)
        if compact.startswith(WRITING_ARCHIVE_DB):
            return page(compact, WRITING_ARCHIVE_DB)
        return page(compact, "unexpected-database")

    def retrieve_database(self, database_id):
        sources = [
            {"id": target.data_source_id}
            for target in workflow.archive_table_targets(getattr(self, "archive_tables_content", ""))
            if workflow.notion_id(target.database_id) == workflow.notion_id(database_id)
        ]
        return {"object": "database", "id": database_id, "data_sources": sources}

    def retrieve_database_identity(self, database_id):
        return self.retrieve_database(database_id)

    def archive_page(self, page_id):
        self.archive_calls.append(page_id)
        return {"id": page_id}

    def create_archive_row(self, database_id, candidate, **kwargs):
        self.created_archive_rows.append((database_id, candidate, kwargs))
        return {"id": TARGET_ID, "url": f"https://example.invalid/notion/{TARGET_ID}"}

    def retrieve_archive_tables_content(self, page_id):
        return getattr(self, "archive_tables_content", "")

    def update_archive_tables_content(self, page_id, content):
        self.archive_tables_page_id = page_id
        self.archive_tables_content = content
        self.archive_tables_updates = getattr(self, "archive_tables_updates", [])
        self.archive_tables_updates.append((page_id, content))
        return {"id": page_id}

    def create_safety_log_page(self, parent_page_id, **kwargs):
        self.safety_log_rows.append((parent_page_id, kwargs))
        return {"id": "safety-log-page-id", "url": "https://example.invalid/notion/safety-log-page-id"}

    def create_undo_ledger_row(self, database_id, **kwargs):
        self.undo_rows.append((database_id, kwargs))
        return {"id": "undo-ledger-page-id", "url": "https://example.invalid/notion/undo-ledger-page-id"}

    def create_manual_match_ledger_row(self, database_id, **kwargs):
        return {"id": "manual-ledger-page-id", "url": "https://example.invalid/notion/manual-ledger-page-id"}

    def update_ledger_stability(self, page_id, stability):
        self.ledger_updates.append((page_id, stability))
        return {"id": page_id}


class PageScopeTest(unittest.TestCase):
    def test_explicit_pair_requires_parent_or_metadata_proof_of_both_identities(self):
        database_id = "11111111111111111111111111111111"
        data_source_id = "22222222222222222222222222222222"
        database_parent = {"parent": {"type": "database_id", "database_id": database_id}}
        data_source_parent = {"parent": {"type": "data_source_id", "data_source_id": data_source_id}}
        metadata = {"object": "database", "id": database_id, "data_sources": [{"id": data_source_id}]}

        self.assertFalse(workflow.page_in_scope(database_parent, database_id, data_source_id))
        self.assertFalse(workflow.page_in_scope(data_source_parent, database_id, data_source_id))
        self.assertTrue(workflow.page_in_scope(database_parent, database_id, data_source_id, metadata))
        self.assertTrue(workflow.page_in_scope(data_source_parent, database_id, data_source_id, metadata))
        self.assertFalse(workflow.page_in_scope(data_source_parent, "33333333333333333333333333333333", data_source_id, metadata))
        self.assertFalse(workflow.page_in_scope(data_source_parent, database_id, data_source_id, {**metadata, "data_sources": []}))

    def test_database_only_parent_rejects_multiple_database_sources(self):
        database_id = "11111111111111111111111111111111"
        data_source_id = "22222222222222222222222222222222"
        page = {"parent": {"type": "database_id", "database_id": database_id}}
        metadata = {
            "object": "database",
            "id": database_id,
            "data_sources": [{"id": data_source_id}, {"id": "33333333333333333333333333333333"}],
        }

        self.assertFalse(workflow.page_in_scope(page, database_id, data_source_id, metadata))

    def test_data_source_only_parent_accepts_complete_metadata_with_multiple_sources(self):
        database_id = "11111111111111111111111111111111"
        data_source_id = "22222222222222222222222222222222"
        page = {"parent": {"type": "data_source_id", "data_source_id": data_source_id}}
        metadata = {
            "object": "database",
            "id": database_id,
            "data_sources": [{"id": data_source_id}, {"id": "33333333333333333333333333333333"}],
        }

        self.assertTrue(workflow.page_in_scope(page, database_id, data_source_id, metadata))

    def test_source_scope_preserves_connector_id_and_requires_a_complete_matching_pair(self):
        source = {"parent": {"type": "data_source_id", "data_source_id": "22222222222222222222222222222222"}}
        config_pair = {
            "source_database_id": "22222222-2222-2222-2222-222222222222",
            "source_database_owner_id": "11111111111111111111111111111111",
            "source_data_source_id": "22222222222222222222222222222222",
        }
        self.assertEqual(
            ("11111111111111111111111111111111", "22222222222222222222222222222222"),
            workflow.source_page_scope(config_pair),
        )
        metadata = {"object": "database", "id": config_pair["source_database_owner_id"], "data_sources": [{"id": config_pair["source_data_source_id"]}]}
        self.assertTrue(workflow.page_in_scope(source, *workflow.source_page_scope(config_pair), database_metadata=metadata))
        self.assertEqual((SOURCE_DB, None), workflow.source_page_scope({"source_database_id": SOURCE_DB}))
        for incomplete in (
            {"source_database_id": config_pair["source_database_id"], "source_data_source_id": config_pair["source_data_source_id"]},
            {**config_pair, "source_data_source_id": "33333333333333333333333333333333"},
        ):
            scope = workflow.source_page_scope(incomplete)
            self.assertFalse(workflow.page_in_scope(source, *scope))

    def test_verify_page_scope_matches_typed_database_and_data_source_identities(self):
        class Client:
            def __init__(self, result):
                self.result = result

            def retrieve_page(self, _page_id):
                return self.result

            def retrieve_database_identity(self, database_id):
                return {"object": "database", "id": database_id, "data_sources": [{"id": "22222222222222222222222222222222"}]}

        source = {
            "archived": False,
            "parent": {
                "type": "data_source_id",
                "data_source_id": "22222222-2222-2222-2222-222222222222",
            },
        }
        self.assertIs(
            source,
            workflow.verify_page_scope(
                Client(source),
                "page-id",
                "11111111111111111111111111111111",
                "Source",
                data_source_id="22222222222222222222222222222222",
            ),
        )

        database = {
            "archived": False,
            "parent": {"type": "database_id", "database_id": "11111111-1111-1111-1111-111111111111"},
        }
        self.assertIs(
            database,
            workflow.verify_page_scope(
                Client(database), "page-id", "11111111111111111111111111111111", "Target"
            ),
        )

    def test_verify_page_scope_rejects_wrong_missing_and_conflicting_identity_evidence(self):
        class Client:
            def __init__(self, result):
                self.result = result

            def retrieve_page(self, _page_id):
                return self.result

        parent_cases = (
            {"type": "data_source_id", "data_source_id": "33333333333333333333333333333333"},
            {"type": "data_source_id", "data_source_id": "22222222222222222222222222222222", "database_id": "33333333333333333333333333333333"},
            {"type": "database_id", "database_id": "22222222222222222222222222222222"},
            {"type": "database_id", "database_id": "11111111111111111111111111111111", "data_source_id": "33333333333333333333333333333333"},
            {"type": "data_source_id"},
            {"type": "unknown", "data_source_id": "22222222222222222222222222222222"},
        )
        for parent in parent_cases:
            with self.subTest(parent=parent), self.assertRaises(workflow.WorkflowError):
                workflow.verify_page_scope(
                    Client({"archived": False, "parent": parent}),
                    "page-id",
                    "11111111111111111111111111111111",
                    "Source",
                    data_source_id="22222222222222222222222222222222",
                )
        with self.assertRaises(workflow.WorkflowError):
            workflow.verify_page_scope(
                Client({"archived": False, "parent": {"type": "data_source_id", "data_source_id": "22222222222222222222222222222222"}}),
                "page-id", "11111111111111111111111111111111", "Source",
            )


def config():
    return {
        "source_database_id": SOURCE_DB,
        "ledger_database_id": LEDGER_DB,
        "target_databases": {"alpha": TARGET_DB},
    }


def real_config():
    return {
        "mode": "real",
        "source_database_id": SOURCE_DB,
        "archive_tables_page_id": ARCHIVE_TABLES_PAGE_ID,
        "archive_tables": {
            "research": "research",
            "writing": "writing",
            "admin": "admin",
        },
        "project_categories": {
            "research": RESEARCH_PROJECT_ID,
            "writing": WRITING_PROJECT_ID,
            "admin": ADMIN_PROJECT_ID,
        },
    }


def real_status_config():
    cfg = real_config()
    cfg.pop("project_categories")
    return cfg


def moved_record(target_id=TARGET_ID):
    return {
        "session_id": "session-1",
        "operation_id": "op-1",
        "batch_id": 1,
        "batch_number": 1,
        "source_page_id": SOURCE_ID,
        "source_url": f"https://example.invalid/notion/{SOURCE_ID}",
        "target_page_id": target_id,
        "target_url": f"https://example.invalid/notion/{target_id}",
        "category": "alpha",
        "name": "moved item",
        "ledger_page_id": "ledger-page-id",
    }


def dismissed_record(page_id=SOURCE_ID):
    candidate = workflow.Candidate.from_notion_page(page(page_id, SOURCE_DB))
    return {
        "action": "dismissed",
        "session_id": "session-1",
        "operation_id": "dismiss-op-1",
        "batch_id": 1,
        "batch_number": 1,
        "source_page_id": page_id,
        "source_url": f"https://example.invalid/notion/{page_id}",
        "category": candidate.category,
        "name": candidate.name,
        "fingerprint": workflow.candidate_fingerprint(candidate),
    }


def archive_tables_content():
    return f"""<details>
<summary>research</summary>
\t<database url="https://example.invalid/notion/{RESEARCH_ARCHIVE_DB}" inline="true" data-source-url="collection://FAKE_RESEARCH_DATA_SOURCE_ID">research</database>
</details>
<details>
<summary>writing</summary>
\t<database url="https://example.invalid/notion/{WRITING_ARCHIVE_DB}" inline="true" data-source-url="collection://FAKE_WRITING_DATA_SOURCE_ID">writing</database>
</details>
<details>
<summary>admin</summary>
\t<database url="https://example.invalid/notion/{ADMIN_ARCHIVE_DB}" inline="true" data-source-url="collection://FAKE_ADMIN_DATA_SOURCE_ID">admin</database>
</details>
"""


class SessionOptionsTest(unittest.TestCase):
    def test_options_default_from_config(self):
        cfg = {"batch_size": 8, "move_limit": 40}
        args = argparse.Namespace(batch_size=None, move_limit=None)

        self.assertEqual(workflow.organize_options(cfg, args), {"batch_size": 8, "move_limit": 40})

    def test_options_override_config_and_persist_to_state(self):
        cfg = {"batch_size": 5, "move_limit": 30}
        args = argparse.Namespace(batch_size=9, move_limit=41)
        state = {}

        self.assertEqual(workflow.session_options(state, cfg, args), {"batch_size": 9, "move_limit": 41})
        self.assertEqual(state["session_options"], {"batch_size": 9, "move_limit": 41})


class FieldMappingTest(unittest.TestCase):
    def test_english_field_mapping_reads_candidates_and_writes_archive_rows(self):
        cfg = english_config()
        source = english_source_row(
            SOURCE_ID,
            name="mapped task",
            category="example-category",
            takeaway="learned",
            improvement="next time",
        )

        candidate = workflow.Candidate.from_notion_page(source, cfg)

        self.assertEqual(candidate.name, "mapped task")
        self.assertEqual(candidate.category, "example-category")
        self.assertEqual(candidate.learnings, "learned")
        self.assertEqual(candidate.improvements, "next time")
        self.assertEqual(workflow.eligible_candidate(source, cfg), candidate)

        client = workflow.NotionClient("token")
        with patch.object(client, "request", return_value={"id": TARGET_ID, "url": f"https://example.invalid/notion/{TARGET_ID}"}) as request:
            client.create_archive_row(TARGET_DB, candidate, cfg)

        body = request.call_args.args[2]
        props = body["properties"]
        self.assertIn("Task", props)
        self.assertIn("Takeaway", props)
        self.assertIn("Improvement", props)
        self.assertNotIn("Name", props)
        self.assertEqual(props["Task"]["title"][0]["text"]["content"], "mapped task")



class PrivateJsonPermissionsTest(unittest.TestCase):
    def test_save_json_creates_and_tightens_private_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / ".todo_archive"
            path = runtime_dir / "state.json"
            old_umask = os.umask(0o022)
            try:
                workflow.save_json(path, {"private": "value"})
            finally:
                os.umask(old_umask)

            self.assertEqual(runtime_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(workflow.load_json(path, {}), {"private": "value"})

            runtime_dir.chmod(0o755)
            path.chmod(0o644)
            workflow.save_json(path, {"private": "updated"})
            self.assertEqual(runtime_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(workflow.load_json(path, {}), {"private": "updated"})


class AutoContinueActiveBatchTest(unittest.TestCase):
    def test_legacy_string_skip_keeps_its_restored_active_batch_handled(self):
        state = {
            "batch_id": 8,
            "batch": [{"source_page_id": "abc123"}],
            "skipped": ["abc123"],
        }

        self.assertEqual(workflow.effective_handled_batch_numbers(state), {1})
        self.assertTrue(workflow.batch_complete(state))

    def test_legacy_skip_blocks_ok_in_restored_batch_but_new_batch_can_be_approved(self):
        candidate = workflow.Candidate.from_notion_page(source_row(SOURCE_ID, name="legacy skipped", learnings="x"))

        class SourceClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [source_row(SOURCE_ID, name="legacy skipped", learnings="x")], "has_more": False}
                return {"results": [], "has_more": False}

            def retrieve_page(self, page_id):
                return source_row(SOURCE_ID, name="legacy skipped", learnings="x")

            def create_ledger_row(self, database_id, **kwargs):
                return {"id": "ledger-page-id", "url": "https://example.invalid/notion/ledger-page-id"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            workflow.save_json(config_path, config())
            workflow.save_json(
                state_path,
                {
                    "batch_id": 7,
                    "batch": [candidate.to_state()],
                    "session_id": "session-1",
                    "backup_session_id": "session-1",
                    "skipped": [SOURCE_ID],
                },
            )
            client = SourceClient([])
            active_args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(active_args)
            self.assertEqual(client.created_archive_rows, [])
            workflow.save_json(
                state_path,
                {
                    "batch_id": 7,
                    "batch": [candidate.to_state()],
                    "session_id": "session-1",
                    "backup_session_id": "session-1",
                    "skipped": [SOURCE_ID],
                },
            )
            next_args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None, force=True)
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "preflight"),
                patch.object(workflow, "run_backup"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_next(next_args)
            refreshed = workflow.load_json(state_path, {})
            self.assertEqual(refreshed["batch_id"], 8)
            self.assertEqual([item["source_page_id"] for item in refreshed["batch"]], [SOURCE_ID])
            self.assertEqual(refreshed["skipped"], [SOURCE_ID])
            self.assertEqual(workflow.skipped_batch_numbers(refreshed), set())
            history_snapshot = json.loads(json.dumps(refreshed["skipped"]))
            association_snapshot = json.loads(json.dumps(refreshed["legacy_skip_batch_associations"]))
            with (
                patch.object(workflow, "run_backup", side_effect=["", "saved-session"]),
                patch.object(workflow, "backup_active_batch"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_save(argparse.Namespace(state=state_path))
            refreshed = workflow.load_json(state_path, {})
            self.assertEqual(refreshed["skipped"], history_snapshot)
            self.assertEqual(refreshed["legacy_skip_batch_associations"], association_snapshot)

            ok_args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(ok_args)

        self.assertEqual(len(client.created_archive_rows), 1)

    def test_next_reuses_active_batch_without_config_or_notion(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            workflow.save_json(
                state_path,
                {
                    "batch_id": 7,
                    "batch": [
                        {
                            "source_page_id": "abc123",
                            "source_url": "https://example.invalid/notion/abc123",
                            "name": "sample task",
                            "category": "alpha",
                            "learnings": "learned something",
                            "improvements": "",
                            "created_time": "2026-07-01T00:00:00Z",
                            "last_edited_time": "2026-07-03T04:05:06Z",
                            "fingerprint": "test",
                        }
                    ],
                    "moved": [],
                    "skipped": [],
                },
            )
            args = argparse.Namespace(config=tmp_path / "missing-config.json", state=state_path, limit=5, force=False)
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                workflow.command_next(args)

            rendered = output.getvalue()
            self.assertIn("Continuing previous organize batch.", rendered)
            self.assertIn("sample task", rendered)
            self.assertIn("added: 2026-07-01 00:00", rendered)
            self.assertIn("last edited: 2026-07-03 04:05", rendered)
            self.assertIn("ok 1 3", rendered)
            self.assertIn("dismiss 1", rendered)

    def test_expired_skip_does_not_change_handling_of_the_active_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            state = {
                "batch_id": 7,
                "batch": [
                    {"source_page_id": "abc123", "name": "skipped active item", "category": "alpha", "learnings": "x", "improvements": ""},
                    {"source_page_id": "def456", "name": "unhandled active item", "category": "alpha", "learnings": "y", "improvements": ""},
                ],
                "moved": [],
                "skipped": [{"batch_id": 7, "batch_number": 1, "operation_id": "skip-op", "source_page_id": "abc123", "skipped_at": "2026-09-01T00:00:00Z"}],
            }
            workflow.save_json(state_path, state)
            args = argparse.Namespace(config=root / "missing-config.json", state=state_path, limit=5, force=False)
            output = io.StringIO()

            with patch.object(workflow, "make_batch") as make_batch, contextlib.redirect_stdout(output):
                workflow.command_next(args)

            self.assertEqual(workflow.load_json(state_path, {}), state)
            make_batch.assert_not_called()
            self.assertIn("batch id: 7", output.getvalue())
            self.assertIn("skipped: 1", output.getvalue())

    def test_save_preserves_skip_timestamp_and_active_batch_without_retiming(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            skipped = {"batch_id": 6, "batch_number": 1, "source_page_id": "abc123", "skipped_at": "2026-09-01T00:00:00Z"}
            batch = [{"source_page_id": "abc123", "name": "active item"}]
            state = {"batch_id": 6, "batch": batch, "skipped": [skipped], "backup_session_id": "old-session", "session_id": "old-session"}
            workflow.save_json(state_path, state)
            args = argparse.Namespace(state=state_path)

            with (
                patch.object(workflow, "run_backup", side_effect=["", "new-session"]),
                patch.object(workflow, "backup_active_batch"),
                patch.object(workflow, "utc_now", create=True, side_effect=AssertionError("save must not reset skip time")),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_save(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(updated["batch_id"], 6)
        self.assertEqual(updated["batch"], batch)
        self.assertEqual(updated["skipped"], [skipped])

    def test_next_resume_uses_configured_field_labels_when_config_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            workflow.save_json(config_path, english_config())
            workflow.save_json(
                state_path,
                {
                    "batch_id": 7,
                    "batch": [
                        {
                            "source_page_id": "abc123",
                            "source_url": "https://example.invalid/notion/abc123",
                            "name": "sample task",
                            "category": "example-category",
                            "learnings": "learned something",
                            "improvements": "try another way",
                            "created_time": "2026-07-01T00:00:00Z",
                            "last_edited_time": "2026-07-03T04:05:06Z",
                            "fingerprint": "test",
                        }
                    ],
                    "moved": [],
                    "skipped": [],
                },
            )
            args = argparse.Namespace(config=config_path, state=state_path, limit=5, force=False)
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                workflow.command_next(args)

            rendered = output.getvalue()
            self.assertIn("Takeaway: learned something", rendered)
            self.assertIn("Improvement: try another way", rendered)
            self.assertNotIn("收获: learned something", rendered)


class CandidateTimestampDisplayTest(unittest.TestCase):
    def test_candidate_output_shows_added_and_last_edited(self):
        candidate = workflow.Candidate.from_notion_page(source_row(SOURCE_ID, name="timed item", learnings="learned"))
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            workflow.print_preview_candidates([candidate], real_mode=False)

        rendered = output.getvalue()
        self.assertIn("added: 2026-07-01 00:00", rendered)
        self.assertIn("last edited: 2026-07-02 03:04", rendered)
        self.assertNotIn("done:", rendered)
        self.assertNotIn("completed:", rendered)

    def test_candidate_output_handles_missing_last_edited_time(self):
        row = source_row(SOURCE_ID, name="missing edit time")
        row.pop("last_edited_time")
        candidate = workflow.Candidate.from_notion_page(row)
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            workflow.print_preview_candidates([candidate], real_mode=False)

        self.assertIn("last edited: unknown", output.getvalue())

    def test_dismiss_evidence_rejects_arrow_changes(self):
        before = workflow.Candidate(SOURCE_ID, "", "title → next", "alpha", "body → next", "", "")
        title_changed = workflow.Candidate(SOURCE_ID, "", "title -> next", "alpha", "body → next", "", "")
        body_changed = workflow.Candidate(SOURCE_ID, "", "title → next", "alpha", "body -> next", "", "")
        self.assertFalse(workflow.candidate_snapshot_matches_current(before, title_changed))
        self.assertNotEqual(workflow.candidate_fingerprint(before), workflow.candidate_fingerprint(body_changed))

    def test_real_empty_cleanup_rejects_missing_or_malformed_body(self):
        for bad in (None, {"type": "rich_text", "rich_text": ""}):
            row = real_status_source_row(SOURCE_ID, name="empty", category="research")
            if bad is None:
                del row["properties"]["改进"]
            else:
                row["properties"]["改进"] = bad
            with self.subTest(bad=bad), self.assertRaises(workflow.WorkflowError):
                workflow.empty_checked_candidate(row, real_status_config())

    def test_last_edited_time_is_not_part_of_content_fingerprint(self):
        row = source_row(SOURCE_ID, name="same content", learnings="same", improvements="same")
        first = workflow.Candidate.from_notion_page(row)
        row["last_edited_time"] = "2026-07-05T06:07:08Z"
        second = workflow.Candidate.from_notion_page(row)

        self.assertEqual(workflow.candidate_fingerprint(first), workflow.candidate_fingerprint(second))


class CacheAndCooldownTest(unittest.TestCase):
    def test_database_identity_read_uses_new_version_without_changing_default_requests(self):
        class Response:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        client = workflow.NotionClient("test-token")
        identity = {"object": "database", "id": SOURCE_DB, "data_sources": [{"id": "source-ds"}]}
        with patch("urllib.request.urlopen", side_effect=[Response(identity), Response({"id": SOURCE_ID})]) as urlopen_mock:
            self.assertEqual(identity, client.retrieve_database_identity(SOURCE_DB))
            self.assertEqual({"id": SOURCE_ID}, client.retrieve_page(SOURCE_ID))

        identity_request, page_request = [call.args[0] for call in urlopen_mock.call_args_list]
        self.assertEqual("https://api.notion.com/v1/databases/SRC_DB", identity_request.full_url)
        self.assertEqual("GET", identity_request.method)
        self.assertEqual("2025-09-03", identity_request.get_header("Notion-version"))
        self.assertEqual("2022-06-28", page_request.get_header("Notion-version"))
        with self.assertRaises(workflow.WorkflowError):
            client.request("POST", "/pages", {}, api_version=workflow.DATABASE_IDENTITY_VERSION)
        self.assertEqual(2, urlopen_mock.call_count)

    def test_rate_limit_cooldown_blocks_without_calling_urlopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            workflow.record_rate_limit(
                cache_path,
                '{"additional_data":{"retry_after":"30"}}',
                "/databases/source/query",
            )
            client = workflow.NotionClient("token", cache_path=cache_path)

            with patch("urllib.request.urlopen") as urlopen_mock:
                with self.assertRaises(workflow.WorkflowError):
                    client.retrieve_page("abc")

            urlopen_mock.assert_not_called()

    def test_connector_cooldown_does_not_block_external_api_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            workflow.record_rate_limit(
                cache_path,
                '{"additional_data":{"retry_after":"30"}}',
                "connector source candidate query LIMIT 5",
                mode="connector",
            )
            client = workflow.NotionClient("token", cache_path=cache_path)

            class FakeResponse:
                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def read(self):
                    return b'{"id":"abc"}'

            with patch("urllib.request.urlopen", return_value=FakeResponse()) as urlopen_mock:
                self.assertEqual(client.retrieve_page("abc"), {"id": "abc"})

            urlopen_mock.assert_called_once()

    def test_preflight_uses_fresh_cache_without_notion(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            workflow.mark_preflight_ok(config(), cache_path)

            with patch.object(workflow, "get_client") as get_client_mock:
                workflow.preflight(config(), cache_path=cache_path)

            get_client_mock.assert_not_called()

    def test_make_batch_checks_ledger_before_limited_source_query_without_cache(self):
        source_row = {
            "id": SOURCE_ID,
            "url": f"https://example.invalid/notion/{SOURCE_ID}",
            "created_time": "2026-07-01T00:00:00Z",
            "properties": {
                "完成": {"type": "checkbox", "checkbox": True},
                "Name": {"type": "title", "title": [{"plain_text": "same name"}]},
                "category": rich_text("alpha"),
                "收获": rich_text("learned"),
                "改进": rich_text("improve"),
            },
        }

        class SourceOnlyClient(FakeClient):
            def __init__(self):
                super().__init__([source_row])
                self.query_count = 0
                self.queries = []

            def query_database(self, database_id, start_cursor=None, page_size=100):
                self.query_count += 1
                self.queries.append((database_id, page_size))
                self.queried_database_id = database_id
                self.queried_page_size = page_size
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [source_row], "has_more": False}
                return {"results": [], "has_more": False}

        client = SourceOnlyClient()
        with patch.object(workflow, "get_client", return_value=client):
            batch = workflow.make_batch(config(), {"moved": [], "skipped": []}, 5)

        self.assertEqual(len(batch), 1)
        self.assertEqual(client.query_count, 3)
        self.assertEqual(client.queries[0], (LEDGER_DB, 100))
        self.assertEqual(client.queries[1], (SOURCE_DB, 15))
        self.assertEqual(client.queries[2], (TARGET_DB, 100))
        self.assertEqual(client.queried_database_id, TARGET_DB)
        self.assertEqual(client.queried_page_size, 100)


class BatchSelectionTest(unittest.TestCase):
    def test_reappeared_candidate_approval_gets_new_operation_id_after_old_skip(self):
        source = source_row(SOURCE_ID, name="reappeared", learnings="learned")
        candidate = workflow.Candidate.from_notion_page(source)
        base_operation = workflow.operation_id("session-1", SOURCE_ID, 1)

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            approval_config = config()
            approval_config.pop("ledger_database_id")
            workflow.save_json(config_path, approval_config)
            workflow.save_json(
                state_path,
                {
                    "batch_id": 2,
                    "batch": [candidate.to_state()],
                    "session_id": "session-1",
                    "backup_session_id": "session-1",
                    "moved": [],
                    "skipped": [{
                        "batch_id": 1,
                        "batch_number": 1,
                        "operation_id": base_operation,
                        "session_id": "session-1",
                        "source_page_id": SOURCE_ID,
                        "skipped_at": "2026-01-01T00:00:00Z",
                    }],
                },
            )
            client = SourceClient([])
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"), contextlib.redirect_stdout(io.StringIO()):
                workflow.command_ok(args)
            updated = workflow.load_json(state_path, {})

        self.assertEqual(len(client.created_archive_rows), 1)
        self.assertEqual(updated["moved"][0]["operation_id"], f"{base_operation}-r1")
        self.assertEqual(client.archive_calls, [])

    def make_batch_with_skip_state(self, rows, state, now):
        class SourceClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": rows, "has_more": False}
                return {"results": [], "has_more": False}

        client = SourceClient([])
        with (
            patch.object(workflow, "get_client", return_value=client),
            patch.object(workflow, "backup_record"),
            patch.object(workflow, "utc_now", create=True, return_value=now) as clock,
        ):
            batch = workflow.make_batch(config(), state, 20)
        return batch, clock

    def test_skip_expiry_uses_utc_boundary_and_one_shared_now(self):
        now = datetime(2026, 2, 1, 12, tzinfo=timezone.utc)
        rows = [
            source_row("still-skipped", name="still skipped", learnings="x"),
            source_row("boundary-expired", name="boundary expired", learnings="x"),
        ]
        state = {
            "batch_id": 4,
            "session_id": "session-1",
            "backup_session_id": "session-1",
            "moved": [],
            "skipped": [
                {"source_page_id": "still-skipped", "skipped_at": "2026-01-31T12:00:01Z"},
                {"source_page_id": "boundary-expired", "skipped_at": "2026-01-31T07:00:00-05:00"},
            ],
        }

        batch, clock = self.make_batch_with_skip_state(rows, state, now)

        self.assertEqual([candidate.source_page_id for candidate in batch], ["boundary-expired"])
        clock.assert_called_once_with()
        self.assertEqual(state["batch_id"], 4)
        self.assertEqual(state["skipped"][0]["skipped_at"], "2026-01-31T12:00:01Z")

    def test_skip_history_uses_latest_valid_time_and_preserves_legacy_semantics(self):
        now = datetime(2026, 2, 1, 12, tzinfo=timezone.utc)
        ids = ["latest-valid", "expired-with-invalid", "old-dict", "old-string", "invalid-only", "future-only", "valid-plus-future", "invalid-then-valid", "overflow-only", "valid-plus-overflow"]
        rows = [source_row(item, name=item, learnings="x") for item in ids]
        skipped = [
            {"source_page_id": "latest-valid", "skipped_at": "2026-02-01T06:00:00Z"},
            {"source_page_id": "latest-valid", "skipped_at": "2026-01-30T06:00:00Z"},
            {"source_page_id": "expired-with-invalid", "skipped_at": "2026-01-31T11:00:00Z"},
            {"source_page_id": "expired-with-invalid", "skipped_at": "2026-02-02T00:00:00Z"},
            {"source_page_id": "expired-with-invalid", "skipped_at": "not-a-time"},
            {"source_page_id": "old-dict"},
            "old-string",
            {"source_page_id": "invalid-only", "skipped_at": "2026-01-31T12:00:00"},
            {"source_page_id": "invalid-only", "skipped_at": "not-a-time"},
            {"source_page_id": "future-only", "skipped_at": "2026-02-02T00:00:00Z"},
            {"source_page_id": "valid-plus-future", "skipped_at": "2026-02-01T11:00:00Z"},
            {"source_page_id": "valid-plus-future", "skipped_at": "2026-02-02T00:00:00Z"},
            {"source_page_id": "invalid-then-valid", "skipped_at": "not-a-time"},
            {"source_page_id": "invalid-then-valid", "skipped_at": "2026-02-01T11:00:00Z"},
            {"source_page_id": "overflow-only", "skipped_at": "0001-01-01T00:00:00+01:00"},
            {"source_page_id": "valid-plus-overflow", "skipped_at": "0001-01-01T00:00:00+01:00"},
            {"source_page_id": "valid-plus-overflow", "skipped_at": "2026-02-01T11:00:00Z"},
        ]
        state = {"batch_id": 2, "session_id": "session-1", "backup_session_id": "session-1", "moved": [], "skipped": skipped}

        batch, _ = self.make_batch_with_skip_state(rows, state, now)

        self.assertEqual(
            [candidate.source_page_id for candidate in batch],
            ["expired-with-invalid", "old-dict", "old-string"],
        )
        self.assertEqual(state["skipped"], skipped)

    def test_real_preview_applies_skip_expiry_without_mutating_skip_history(self):
        now = datetime(2026, 2, 1, 12, tzinfo=timezone.utc)
        row = real_status_source_row("expired-real-skip", name="expired", category="research", learnings="x")
        class RealClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [row], "has_more": False}
                return {"results": [], "has_more": False}

        state = {"batch_id": 3, "skipped": [{"source_page_id": "expired-real-skip", "skipped_at": "2026-01-31T12:00:00Z"}]}
        snapshot = json.loads(json.dumps(state))
        with patch.object(workflow, "get_client", return_value=RealClient([])), patch.object(workflow, "utc_now", create=True, return_value=now):
            batch, _, _ = workflow.make_preview_batch(real_status_config(), state, 5)

        self.assertEqual([candidate.source_page_id for candidate in batch], ["expired-real-skip"])
        self.assertEqual(state, snapshot)

    def test_checked_empty_rows_are_pending_in_order_without_counting_toward_batch(self):
        first_empty = source_row("empty-first", name="empty first")
        eligible = source_row("eligible-one", name="eligible", learnings="learned")
        later_empty = source_row("empty-later", name="empty later")

        class OrderedClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.queries = []

            def query_database(self, database_id, start_cursor=None, page_size=100):
                self.queries.append((database_id, page_size))
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [first_empty, eligible, later_empty], "has_more": False}
                return {"results": [], "has_more": False}

        client = OrderedClient()
        state = {"moved": [], "skipped": [], "batch_id": 3, "session_id": "session-1"}

        with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record") as backup:
            batch = workflow.make_batch(config(), state, 1)

        self.assertEqual([item.name for item in batch], ["eligible"])
        self.assertEqual(client.archive_calls, [])
        self.assertEqual(len(state["empty_cleanup"]), 1)
        self.assertEqual(state["empty_cleanup"][0]["name_hint"], "empty first")
        self.assertEqual(state["_empty_cleanup_this_batch"][0]["batch"], 3)
        backup.assert_called_once()

    def test_make_batch_continues_to_next_source_page_after_empty_rows(self):
        empty_page = source_row("empty-page-one", name="empty page one")
        eligible = source_row("eligible-page-two", name="eligible page two", learnings="learned")

        class PagedClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.source_queries = 0

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    self.source_queries += 1
                    if start_cursor is None:
                        return {"results": [empty_page], "has_more": True, "next_cursor": "page-2"}
                    return {"results": [eligible], "has_more": False}
                return {"results": [], "has_more": False}

        client = PagedClient()
        state = {"moved": [], "skipped": [], "batch_id": 4, "session_id": "session-1"}

        with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
            batch = workflow.make_batch(config(), state, 1)

        self.assertEqual([item.name for item in batch], ["eligible page two"])
        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.source_queries, 2)

    def test_make_batch_records_manual_match_without_candidate_or_duplicate_copy(self):
        source = source_row(SOURCE_ID, name="manual item", learnings="learned", improvements="better")
        target = archive_row(TARGET_ID, name="manual item", learnings="learned", improvements="better")

        class ManualMatchClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.manual_rows = []

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [source], "has_more": False}
                if database_id == TARGET_DB:
                    return {"results": [target], "has_more": False}
                return {"results": [], "has_more": False}

            def create_manual_match_ledger_row(self, database_id, **kwargs):
                self.manual_rows.append((database_id, kwargs))
                return {"id": "manual-ledger-page-id", "url": "https://example.invalid/notion/manual-ledger-page-id"}

        client = ManualMatchClient()
        state = {"moved": [], "skipped": [], "batch_id": 5, "session_id": "session-1"}

        with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
            batch = workflow.make_batch(config(), state, 1)

        self.assertEqual(batch, [])
        self.assertEqual(len(state["manual_matches"]), 1)
        self.assertEqual(state["manual_matches"][0]["target_page_id"], TARGET_ID)
        self.assertEqual(len(state["_manual_matched_this_batch"]), 1)
        self.assertEqual(client.manual_rows[0][0], LEDGER_DB)

    def test_make_batch_does_not_manual_match_when_archive_content_differs(self):
        source = source_row(SOURCE_ID, name="manual item", learnings="learned", improvements="better")
        target = archive_row(TARGET_ID, name="manual item", learnings="old", improvements="better")

        class DifferentArchiveClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [source], "has_more": False}
                if database_id == TARGET_DB:
                    return {"results": [target], "has_more": False}
                return {"results": [], "has_more": False}

        client = DifferentArchiveClient([])
        state = {"moved": [], "skipped": [], "batch_id": 5, "session_id": "session-1"}

        with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
            batch = workflow.make_batch(config(), state, 1)

        self.assertEqual([item.name for item in batch], ["manual item"])
        self.assertEqual(state.get("manual_matches"), None)


class PendingRemovalVisibilityTest(unittest.TestCase):
    def test_pending_moved_sources_still_in_source_are_reported(self):
        moved_source = source_row(SOURCE_ID, name="already categorized", learnings="learned")

        class PendingClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [ledger_page()], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [moved_source], "has_more": False}
                return {"results": [], "has_more": False}

        pending = workflow.pending_moved_sources_still_in_source(config(), PendingClient([]))

        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].name, "already categorized")
        self.assertEqual(pending[0].category, "alpha")
        self.assertTrue(pending[0].completed)

    def test_pending_moved_source_reports_unchecked_completion_state(self):
        moved_source = source_row(SOURCE_ID, name="already categorized but unchecked", done=False, learnings="learned")

        class PendingUncheckedClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [ledger_page()], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [moved_source], "has_more": False}
                return {"results": [], "has_more": False}

        pending = workflow.pending_moved_sources_still_in_source(config(), PendingUncheckedClient([]))

        self.assertEqual(len(pending), 1)
        self.assertFalse(pending[0].completed)

    def test_removed_ledger_rows_are_not_reported_as_pending(self):
        moved_source = source_row(SOURCE_ID, name="already removed", learnings="learned")
        removed_ledger = ledger_page()
        removed_ledger["properties"]["stability"] = select("removed")

        class RemovedClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [removed_ledger], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [moved_source], "has_more": False}
                return {"results": [], "has_more": False}

        pending = workflow.pending_moved_sources_still_in_source(config(), RemovedClient([]))

        self.assertEqual(pending, [])


class RealModePreviewTest(unittest.TestCase):
    def write_json(self, path, data):
        workflow.save_json(path, data)

    def test_active_batch_backup_includes_content_fingerprint_for_ok_recheck(self):
        candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        state = {
            "backup_session_id": "session-1",
            "batch_id": 3,
            "batch": [candidate.to_state()],
        }

        with patch.object(workflow, "run_backup") as run_backup:
            workflow.backup_active_batch(state)

        payload = run_backup.call_args.kwargs["input_json"]
        self.assertEqual(
            payload["content_fingerprint"], workflow.candidate_fingerprint(candidate)
        )

    def test_candidate_state_round_trips_content_fingerprint(self):
        candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        persisted = candidate.to_state()

        restored = workflow.Candidate.from_state(persisted)

        self.assertEqual(
            restored.content_fingerprint, workflow.candidate_fingerprint(candidate)
        )

    def test_real_ok_rejects_missing_or_invalid_content_fingerprint_before_client_use(self):
        candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        for fingerprint in (None, "not-a-sha256"):
            with self.subTest(fingerprint=fingerprint), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                config_path = tmp_path / "real_profile.json"
                state_path = tmp_path / "state.json"
                state_candidate = candidate.to_state()
                if fingerprint is None:
                    state_candidate.pop("content_fingerprint")
                else:
                    state_candidate["content_fingerprint"] = fingerprint
                self.write_json(config_path, real_config())
                self.write_json(
                    state_path,
                    {
                        "batch": [state_candidate],
                        "batch_id": 1,
                        "moved": [],
                        "skipped": [],
                        "backup_session_id": "session-1",
                    },
                )
                args = argparse.Namespace(
                    config=config_path,
                    state=state_path,
                    items=["1", "to", "research"],
                    real_write_confirm=None,
                )

                with (
                    patch.object(workflow, "get_client") as get_client,
                    self.assertRaises(workflow.WorkflowError),
                ):
                    workflow.command_ok(args)

                get_client.assert_not_called()

    def test_real_next_then_ok_uses_persisted_content_fingerprint(self):
        source = real_status_source_row(
            SOURCE_ID,
            name="previewed item",
            category="research",
            learnings="reusable note",
            improvements="1. keep <literal>",
        )

        class FlowClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [source], "has_more": False}
                return {"results": [], "has_more": False}

            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            client = FlowClient()
            next_args = argparse.Namespace(
                config=config_path,
                state=state_path,
                batch_size=5,
                move_limit=None,
                force=False,
            )

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_next(next_args)

            staged = workflow.load_json(state_path, {})
            self.assertRegex(staged["batch"][0]["content_fingerprint"], r"^[0-9a-f]{64}$")
            # The page read may resegment rich text or change its annotations.
            source["properties"]["改进"]["rich_text"] = [
                {"plain_text": "1. ", "annotations": {"bold": True}},
                {"plain_text": "keep <literal>"},
            ]
            ok_args = argparse.Namespace(
                config=config_path,
                state=state_path,
                items=["1"],
                real_write_confirm=None,
            )
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(ok_args)

        self.assertEqual(1, len(client.created_archive_rows))
        self.assertEqual(RESEARCH_ARCHIVE_DB, client.created_archive_rows[0][0])
        self.assertEqual(client.created_archive_rows[0][1].improvements, "1. keep <literal>")

    def test_real_ok_rejects_changed_content_before_archive_or_manual_match(self):
        approved = real_status_source_row(
            SOURCE_ID,
            name="approved item",
            category="research",
            learnings="approved note",
        )
        changed = real_status_source_row(
            SOURCE_ID,
            name="changed after preview",
            category="research",
            learnings="approved note",
        )

        class ChangedClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_queries = []

            def retrieve_page(self, page_id):
                return changed

            def query_database(self, database_id, start_cursor=None, page_size=100):
                self.archive_queries.append(database_id)
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(
                state_path,
                {
                    "batch": [workflow.real_candidate_from_notion_page(approved, real_status_config()).to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                },
            )
            client = ChangedClient()
            args = argparse.Namespace(
                config=config_path,
                state=state_path,
                items=["1"],
                real_write_confirm=None,
            )

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                self.assertRaises(workflow.WorkflowError),
            ):
                workflow.command_ok(args)

        self.assertEqual([], client.created_archive_rows)
        self.assertEqual([], client.archive_queries)

    def test_real_next_routes_status_category_by_visible_name(self):
        eligible = real_status_source_row(
            "eligible-status",
            name="status-backed item",
            category="research",
            learnings="reusable note",
        )

        class StatusClient(FakeClient):
            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [eligible], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None, force=False)

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "get_client", return_value=StatusClient([])),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_next(args)

            state = workflow.load_json(state_path, {})

        self.assertEqual("research", state["batch"][0]["category"])
        self.assertEqual(["research"], state["batch"][0]["category_options"])

    def test_real_ok_routes_status_category_to_matching_archive_target(self):
        source = real_status_source_row(
            SOURCE_ID,
            name="status-backed item",
            category="research",
            learnings="reusable note",
        )
        snapshot = workflow.real_candidate_from_notion_page(source, real_status_config())

        class StatusWriteClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

            def query_database(self, database_id, start_cursor=None, page_size=100):
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(
                state_path,
                {
                    "batch": [snapshot.to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            client = StatusWriteClient()
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(args)

        self.assertEqual(RESEARCH_ARCHIVE_DB, client.created_archive_rows[0][0])
        self.assertEqual("research", client.created_archive_rows[0][1].category)

    def test_real_next_fails_closed_for_empty_malformed_or_unmapped_status(self):
        category_properties = [
            status(None),
            {"type": "status", "status": "private-category"},
            status("private-category"),
        ]
        for category_property in category_properties:
            with self.subTest(category=category_property):
                row = real_status_source_row(
                    "status-problem",
                    name="private task",
                    category="research",
                    learnings="private note",
                )
                row["properties"]["category"] = category_property

                class StatusClient(FakeClient):
                    def query_database(self, database_id, start_cursor=None, page_size=100):
                        if database_id == SOURCE_DB:
                            return {"results": [row], "has_more": False}
                        return {"results": [], "has_more": False}

                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    config_path = tmp_path / "real_profile.json"
                    state_path = tmp_path / "state.json"
                    self.write_json(config_path, real_status_config())
                    self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
                    args = argparse.Namespace(
                        config=config_path,
                        state=state_path,
                        batch_size=5,
                        move_limit=None,
                        force=False,
                    )
                    client = StatusClient([])

                    with (
                        patch.object(workflow, "preflight"),
                        patch.object(workflow, "get_client", return_value=client),
                        patch.object(workflow, "run_backup", return_value="session-1"),
                        contextlib.redirect_stdout(io.StringIO()),
                        self.assertRaises(workflow.WorkflowError) as raised,
                    ):
                        workflow.command_next(args)

                    state = workflow.load_json(state_path, {})

                self.assertEqual([], state["batch"])
                self.assertEqual([], client.created_archive_rows)
                self.assertNotIn("private-category", str(raised.exception))
                self.assertNotIn("private task", str(raised.exception))

    def test_real_done_waits_for_confirm_source_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            target_id = "FAKE_CREATED_TARGET_PAGE_ID"
            record = dict(moved_record(target_id=target_id), category="research", name="real item")
            record.pop("ledger_page_id")
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"moved": [record], "manual_matches": [], "skipped": []})
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                workflow.command_done(argparse.Namespace(config=config_path, state=state_path))

            updated = workflow.load_json(state_path, {})
            self.assertTrue(updated["awaiting_done_confirm"])
            self.assertIn("Confirm today's changes?", output.getvalue())
            self.assertNotIn("Real mode source cleanup is not enabled yet", output.getvalue())

    def test_real_confirm_requires_saved_archive_table_row_before_source_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            source = real_source_row(SOURCE_ID, name="real item", categories=[RESEARCH_PROJECT_ID], learnings="learned")
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [
                        {
                            "source_page_id": SOURCE_ID,
                            "source_url": f"https://example.invalid/notion/{SOURCE_ID}",
                            "name": "real item",
                            "category": "alpha",
                            "learnings": "learned",
                            "improvements": "",
                            "created_time": "2026-07-01T00:00:00Z",
                            "fingerprint": "test",
                        }
                    ],
                    "moved": [dict(moved_record(target_id=RESEARCH_ARCHIVE_DB), category="research", name="real item")],
                    "skipped": [],
                    "awaiting_done_confirm": True,
                },
            )

            class CleanupClient(FakeClient):
                def __init__(self):
                    super().__init__([])
                    self.archive_tables_content = archive_tables_content()

                def retrieve_page(self, page_id):
                    if workflow.notion_id(page_id) == SOURCE_ID:
                        return source
                    return super().retrieve_page(page_id)

            output = io.StringIO()
            client = CleanupClient()

            with patch.object(workflow, "get_client", return_value=client), contextlib.redirect_stdout(output):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))

            self.assertIn("current source content is not saved in the target archive database row", output.getvalue())
            self.assertEqual(client.archive_calls, [])

    def test_real_confirm_finalizes_without_notion_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            target_id = "FAKE_CREATED_TARGET_PAGE_ID"
            source = real_source_row(SOURCE_ID, name="real item", categories=[RESEARCH_PROJECT_ID], learnings="learned")
            target = archive_row(target_id, name="real item", learnings="learned")
            target["parent"]["database_id"] = RESEARCH_ARCHIVE_DB
            record = dict(moved_record(target_id=target_id), category="research", name="real item")
            record.pop("ledger_page_id")
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "moved": [record],
                    "manual_matches": [],
                    "skipped": [],
                    "awaiting_done_confirm": True,
                },
            )

            class CleanupClient(FakeClient):
                def __init__(self):
                    super().__init__([])
                    self.archive_tables_content = archive_tables_content()

                def retrieve_page(self, page_id):
                    compact = workflow.notion_id(page_id)
                    if compact == SOURCE_ID:
                        return source
                    if compact == target_id:
                        return target
                    return super().retrieve_page(page_id)

            output = io.StringIO()
            client = CleanupClient()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))

            updated = workflow.load_json(state_path, {})
            self.assertEqual(client.archive_calls, [SOURCE_ID])
            self.assertEqual(client.ledger_updates, [])
            self.assertEqual(updated["moved"], [])
            self.assertEqual(len(updated["removed"]), 1)

    def test_real_confirm_does_not_cleanup_undone_or_skipped_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            target_id = "FAKE_CREATED_TARGET_PAGE_ID"
            source = real_source_row(SOURCE_ID, name="real item", categories=[RESEARCH_PROJECT_ID], learnings="learned")
            target = archive_row(target_id, name="real item", learnings="learned")
            target["parent"]["database_id"] = RESEARCH_ARCHIVE_DB
            record = dict(moved_record(target_id=target_id), category="research", name="real item")
            record.pop("ledger_page_id")
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "moved": [record],
                    "manual_matches": [],
                    "skipped": [{"source_page_id": SOURCE_ID}],
                    "undone": [record],
                    "awaiting_done_confirm": True,
                },
            )

            class CleanupClient(FakeClient):
                def __init__(self):
                    super().__init__([])
                    self.archive_tables_content = archive_tables_content()

                def retrieve_page(self, page_id):
                    compact = workflow.notion_id(page_id)
                    if compact == SOURCE_ID:
                        return source
                    if compact == target_id:
                        return target
                    return super().retrieve_page(page_id)

            output = io.StringIO()
            client = CleanupClient()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))

            updated = workflow.load_json(state_path, {})
            self.assertEqual(client.archive_calls, [])
            self.assertTrue(updated["awaiting_done_confirm"])
            self.assertEqual(len(updated["moved"]), 1)
            self.assertEqual(len(updated["needs_review"]), 1)
            self.assertIn("undone", updated["needs_review"][0]["needs_review"])

    def test_preview_reports_would_do_items_without_writes(self):
        empty = real_source_row("empty-real", name="empty real", categories=[RESEARCH_PROJECT_ID])
        manual_source = real_source_row(
            SOURCE_ID,
            name="manual real",
            categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID],
            learnings="learned",
            improvements="better",
        )
        manual_target = real_archive_row(
            TARGET_ID,
            name="manual real",
            categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID],
            learnings="learned",
            improvements="better",
        )
        eligible = real_source_row(
            "eligible-real",
            name="eligible real",
            categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID],
            learnings="new",
        )

        class PreviewClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()
                self.manual_rows = []
                self.archive_rows = []
                self.archive_database_queries = []
                self.archive_table_content_reads = 0

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [empty, manual_source, eligible], "has_more": False}
                if database_id in {RESEARCH_ARCHIVE_DB, WRITING_ARCHIVE_DB}:
                    self.archive_database_queries.append(database_id)
                    return {"results": [manual_target], "has_more": False}
                return {"results": [], "has_more": False}

            def retrieve_archive_tables_content(self, page_id):
                self.archive_table_content_reads += 1
                return self.archive_tables_content

            def create_archive_row(self, database_id, candidate):
                self.archive_rows.append((database_id, candidate))
                return {"id": "created"}

            def create_manual_match_ledger_row(self, database_id, **kwargs):
                self.manual_rows.append((database_id, kwargs))
                return {"id": "manual"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None)
            client = PreviewClient()
            output = io.StringIO()

            with patch.object(workflow, "preflight"), patch.object(workflow, "get_client", return_value=client):
                with contextlib.redirect_stdout(output):
                    workflow.command_preview(args)

            rendered = output.getvalue()
            self.assertIn("Mode: real read-only", rendered)
            self.assertIn("Preview only", rendered)
            self.assertIn("Would remove empty completed rows", rendered)
            self.assertIn("[research] empty real", rendered)
            self.assertIn("[research + writing] manual real", rendered)
            self.assertIn("eligible real", rendered)
            self.assertIn("added: 2026-07-01 00:00", rendered)
            self.assertIn("ok 1 to research", rendered)
            self.assertIn("ok 1 to writing", rendered)
            self.assertIn("ok 1 to all", rendered)
            self.assertIn("dismiss 1", rendered)
            self.assertIn("skip 1", rendered)
            self.assertLess(rendered.index("ok 1 to all"), rendered.index("dismiss 1"))
            self.assertLess(rendered.index("dismiss 1"), rendered.index("skip 1"))
            self.assertIn("Manual-match will be checked only when you approve", rendered)
            self.assertEqual(client.archive_calls, [])
            self.assertEqual(client.archive_rows, [])
            self.assertEqual(client.manual_rows, [])
            self.assertEqual(client.archive_database_queries, [])
            self.assertEqual(client.archive_table_content_reads, 0)
            self.assertEqual(workflow.load_json(state_path, {})["batch"], [])

    def test_preview_single_category_prints_simple_ok_choice(self):
        eligible = real_source_row("eligible-real", name="eligible real", categories=[RESEARCH_PROJECT_ID], learnings="new")

        class PreviewClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == LEDGER_DB:
                    return {"results": [], "has_more": False}
                if database_id == SOURCE_DB:
                    return {"results": [eligible], "has_more": False}
                if database_id == RESEARCH_ARCHIVE_DB:
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None)
            output = io.StringIO()

            with patch.object(workflow, "preflight"), patch.object(workflow, "get_client", return_value=PreviewClient()):
                with contextlib.redirect_stdout(output):
                    workflow.command_preview(args)

            rendered = output.getvalue()
            self.assertIn("[research] eligible real", rendered)
            self.assertIn("added: 2026-07-01 00:00", rendered)
            self.assertIn("ok 1", rendered)
            self.assertIn("dismiss 1", rendered)
            self.assertIn("skip 1", rendered)
            self.assertLess(rendered.index("ok 1"), rendered.index("dismiss 1"))
            self.assertLess(rendered.index("dismiss 1"), rendered.index("skip 1"))
            self.assertNotIn("ok 1 to all", rendered)

    def test_real_ok_parser_requires_choice_for_multi_category_items(self):
        batch = [
            workflow.Candidate(
                source_page_id=SOURCE_ID,
                source_url="https://example.invalid/notion/source",
                name="multi",
                category="research + writing",
                learnings="learned",
                improvements="",
                created_time="",
                category_options=["research", "writing"],
            )
        ]

        with self.assertRaises(workflow.WorkflowError) as cm:
            workflow.parse_ok_items(["1"], batch, real_mode=True)

        self.assertIn("ok 1 to research", str(cm.exception))
        self.assertEqual(
            workflow.parse_ok_items(["1", "to", "all"], batch, real_mode=True),
            [{"number": 1, "selected_categories": ["research", "writing"]}],
        )

    def test_real_ok_parser_supports_category_names_with_spaces(self):
        batch = [
            workflow.Candidate(
                source_page_id=SOURCE_ID,
                source_url="https://example.invalid/notion/source",
                name="multi",
                category="research + admin",
                learnings="learned",
                improvements="",
                created_time="",
                category_options=["research", "admin"],
            )
        ]

        self.assertEqual(
            workflow.parse_ok_items(["1", "to", "admin"], batch, real_mode=True),
            [{"number": 1, "selected_categories": ["admin"]}],
        )

    def test_real_archive_target_missing_suggests_similar_toggle_database(self):
        cfg = dict(real_config())
        cfg["archive_tables"] = {"example-topic": "Example Topic Archive"}

        with self.assertRaises(workflow.WorkflowError) as cm:
            workflow.require_archive_table_target(cfg, archive_tables_content() + """
<details>
<summary>Example Topic</summary>
\t<database url="https://example.invalid/notion/FAKE_EXAMPLE_TOPIC_DATABASE_ID" inline="true" data-source-url="collection://FAKE_EXAMPLE_TOPIC_DATA_SOURCE_ID">Example Topic</database>
</details>
""", "example-topic")

        self.assertIn("similar table", str(cm.exception))
        self.assertIn("Example Topic", str(cm.exception))

    def test_real_archive_target_missing_without_similar_requests_new_toggle_database(self):
        cfg = dict(real_config())
        cfg["archive_tables"] = {"new category": "new category"}

        with self.assertRaises(workflow.WorkflowError) as cm:
            workflow.require_archive_table_target(cfg, archive_tables_content(), "new category")

        self.assertIn("create a new toggle-table pair", str(cm.exception))

    def test_real_preview_can_stage_batch_locally_for_trial_write(self):
        eligible = real_source_row("eligible-real", name="eligible real", categories=[RESEARCH_PROJECT_ID], learnings="new")

        class PreviewClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [eligible], "has_more": False}
                if database_id == TARGET_DB:
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None, stage_real_trial=True)

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "get_client", return_value=PreviewClient()),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_preview(args)

            state = workflow.load_json(state_path, {})
            self.assertEqual(len(state["batch"]), 1)
            self.assertEqual(state["batch"][0]["source_page_id"], "eligible-real")
            self.assertEqual(state["batch_id"], 1)

    def test_real_next_stages_formal_batch_without_removing_empty_rows(self):
        empty = real_source_row("empty-real", name="empty real", categories=[RESEARCH_PROJECT_ID])
        eligible = real_source_row("eligible-real", name="eligible real", categories=[RESEARCH_PROJECT_ID], learnings="new")

        class NextClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [empty, eligible], "has_more": False}
                if database_id == TARGET_DB:
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None, force=False)
            client = NextClient()
            output = io.StringIO()

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_next(args)

            state = workflow.load_json(state_path, {})
            rendered = output.getvalue()
            self.assertEqual(len(state["batch"]), 1)
            self.assertEqual(state["batch"][0]["source_page_id"], "eligible-real")
            self.assertEqual(client.archive_calls, [])
            self.assertIn("Would remove empty completed rows", rendered)
            self.assertIn("ok 1", rendered)

    def test_real_next_reply_example_uses_configured_candidate_category(self):
        eligible = real_source_row("eligible-real", name="eligible real", categories=[WRITING_PROJECT_ID], learnings="new")

        class NextClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == SOURCE_DB:
                    return {"results": [eligible], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=5, move_limit=None, force=False)
            output = io.StringIO()

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "get_client", return_value=NextClient()),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_next(args)

        rendered = output.getvalue()
        self.assertIn("ok 1 to writing", rendered)
        self.assertNotIn("ok 1 to research", rendered)

    def test_real_ok_requires_category_choice_for_multi_category_without_trial_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            source = real_source_row(SOURCE_ID, name="multi real", categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID], learnings="learned")
            snapshot = workflow.real_candidate_from_notion_page(source, real_config())
            self.write_json(config_path, real_config())
            self.write_json(state_path, {"batch": [snapshot.to_state()], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)

            with self.assertRaises(workflow.WorkflowError) as cm:
                workflow.command_ok(args)

            self.assertIn("ok 1 to research", str(cm.exception))

    def test_real_ok_appends_only_three_properties_to_selected_archive_database(self):
        source = real_source_row(
            SOURCE_ID,
            name="example multi-category task",
            categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID],
            learnings="example takeaway",
        )
        snapshot = workflow.real_candidate_from_notion_page(source, real_config())

        class RealWriteClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == RESEARCH_ARCHIVE_DB:
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [snapshot.to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            client = RealWriteClient()
            args = argparse.Namespace(
                config=config_path,
                state=state_path,
                items=["1", "to", "research"],
                real_write_confirm=None,
            )

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(args)

            self.assertEqual(len(client.created_archive_rows), 1)
            database_id, candidate, kwargs = client.created_archive_rows[0]
            self.assertEqual(database_id, RESEARCH_ARCHIVE_DB)
            self.assertEqual(candidate.category, "research")
            self.assertEqual(kwargs, {})
            self.assertEqual(client.safety_log_rows, [])
            state = workflow.load_json(state_path, {})
            self.assertEqual(state["moved"][0]["category"], "research")
            self.assertNotIn("safety_log_page_id", state["moved"][0])

    def test_real_ok_detects_manual_match_after_light_preview(self):
        source = real_source_row(
            SOURCE_ID,
            name="manual real",
            categories=[RESEARCH_PROJECT_ID],
            learnings="learned",
            improvements="better",
        )
        target = archive_row(TARGET_ID, name="manual real", learnings="learned", improvements="better")
        target["parent"]["database_id"] = RESEARCH_ARCHIVE_DB
        snapshot = workflow.real_candidate_from_notion_page(source, real_config())

        class ManualMatchClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()
                self.archive_database_queries = []

            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == RESEARCH_ARCHIVE_DB:
                    self.archive_database_queries.append(database_id)
                    return {"results": [target], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [snapshot.to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            client = ManualMatchClient()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(argparse.Namespace(config=config_path, state=state_path, items=["1", "to", "research"], real_write_confirm=None))

            state = workflow.load_json(state_path, {})
            self.assertEqual(client.created_archive_rows, [])
            self.assertEqual(client.archive_database_queries, [RESEARCH_ARCHIVE_DB])
            self.assertEqual(len(state["manual_matches"]), 1)
            self.assertEqual(state["manual_matches"][0]["target_page_id"], TARGET_ID)

    def test_real_ok_reuses_archive_database_scan_for_same_category(self):
        source_one_id = SOURCE_ID
        source_two_id = "FAKE_SECOND_SOURCE_PAGE_ID"
        source_one = real_source_row(source_one_id, name="first real", categories=[RESEARCH_PROJECT_ID], learnings="one")
        source_two = real_source_row(source_two_id, name="second real", categories=[RESEARCH_PROJECT_ID], learnings="two")
        snapshot_one = workflow.real_candidate_from_notion_page(source_one, real_config())
        snapshot_two = workflow.real_candidate_from_notion_page(source_two, real_config())

        class ReuseClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()
                self.archive_database_queries = []

            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == source_one_id:
                    return source_one
                if compact == source_two_id:
                    return source_two
                return super().retrieve_page(page_id)

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id == RESEARCH_ARCHIVE_DB:
                    self.archive_database_queries.append(database_id)
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [snapshot_one.to_state(), snapshot_two.to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            client = ReuseClient()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(argparse.Namespace(config=config_path, state=state_path, items=["1", "2"], real_write_confirm=None))

            self.assertEqual(client.archive_database_queries, [RESEARCH_ARCHIVE_DB])
            self.assertEqual([row[0] for row in client.created_archive_rows], [RESEARCH_ARCHIVE_DB, RESEARCH_ARCHIVE_DB])

    def test_real_config_rejects_notion_log_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"

            self.write_json(config_path, dict(real_config(), safety_log_parent_page_id="page-id"))
            with self.assertRaisesRegex(workflow.WorkflowError, "Real mode must not write Notion safety/log/ledger pages"):
                workflow.load_config(config_path)

            self.write_json(config_path, dict(real_config(), ledger_database_id=LEDGER_DB))
            with self.assertRaisesRegex(workflow.WorkflowError, "Real mode must not write Notion safety/log/ledger pages"):
                workflow.load_config(config_path)

    def test_real_ok_to_all_appends_one_row_per_selected_category_table(self):
        source = real_source_row(
            SOURCE_ID,
            name="multi real",
            categories=[RESEARCH_PROJECT_ID, WRITING_PROJECT_ID],
            learnings="ready",
        )
        snapshot = workflow.real_candidate_from_notion_page(source, real_config())

        class RealWriteClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.archive_tables_content = archive_tables_content()

            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

            def query_database(self, database_id, start_cursor=None, page_size=100):
                if database_id in {RESEARCH_ARCHIVE_DB, WRITING_ARCHIVE_DB}:
                    return {"results": [], "has_more": False}
                return {"results": [], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [snapshot.to_state()],
                    "batch_id": 1,
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            client = RealWriteClient()
            args = argparse.Namespace(config=config_path, state=state_path, items=["1", "to", "all"], real_write_confirm=None)

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "run_backup", return_value="session-1"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_ok(args)

            self.assertEqual([row[0] for row in client.created_archive_rows], [RESEARCH_ARCHIVE_DB, WRITING_ARCHIVE_DB])
            state = workflow.load_json(state_path, {})
            self.assertEqual([record["category"] for record in state["moved"]], ["research", "writing"])



class DestructiveActionLedgerValidationTest(unittest.TestCase):
    def write_json(self, path, data):
        workflow.save_json(path, data)

    def run_with_files(self, client, state_data, command):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, state_data)
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], confirm="REMOVE_SOURCES")
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                command(args)
            return workflow.load_json(state_path, {})

    def test_dismiss_records_pending_source_removal_without_archive_row(self):
        source_candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        client = FakeClient([ledger_page()])
        state = {
            "batch_id": 1,
            "batch": [source_candidate.to_state()],
            "moved": [],
            "skipped": [],
            "backup_session_id": "session-1",
            "session_id": "session-1",
        }

        updated = self.run_with_files(client, state, workflow.command_dismiss)

        self.assertEqual(client.created_archive_rows, [])
        self.assertEqual(client.archive_calls, [])
        self.assertEqual(len(updated["dismissed"]), 1)
        self.assertEqual(updated["dismissed"][0]["source_page_id"], SOURCE_ID)
        self.assertEqual(updated["dismissed"][0]["fingerprint"], workflow.candidate_fingerprint(source_candidate))
        self.assertEqual(updated["dismissed"][0]["fingerprint_version"], 2)

    def test_undo_dismiss_restores_item_without_notion_write(self):
        source_candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        state = {
            "batch_id": 1,
            "batch": [source_candidate.to_state()],
            "dismissed": [dismissed_record()],
            "moved": [],
            "skipped": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], confirm="REMOVE_SOURCES")
            output = io.StringIO()

            with (
                patch.object(workflow, "get_client") as get_client,
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_undo(args)

            updated = workflow.load_json(state_path, {})

        get_client.assert_not_called()
        self.assertEqual(updated["dismissed"], [])
        self.assertEqual(len(updated["undone"]), 1)
        self.assertIn("Batch still has unhandled items: 1", output.getvalue())

    def test_done_waits_for_confirmation_when_only_dismissed(self):
        client = FakeClient([])
        state = {"dismissed": [dismissed_record()], "moved": [], "manual_matches": [], "skipped": []}

        updated = self.run_with_files(client, state, workflow.command_done)

        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(client.archive_calls, [])

    def test_confirm_finalizes_dismissed_source_without_target_or_ledger(self):
        client = FakeClient([])
        state = {"dismissed": [dismissed_record()], "moved": [], "skipped": [], "awaiting_done_confirm": True}
        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(updated["dismissed"], [])
        self.assertEqual(len(updated["removed"]), 1)

    def test_confirm_rejects_old_rendered_snapshot_when_api_reads_plain_text(self):
        snapshot = workflow.Candidate(
            source_page_id=SOURCE_ID,
            source_url=f"https://example.invalid/notion/{SOURCE_ID}",
            name="real item",
            category="research",
            learnings="<p>\nconsistent with p-bias \n</p>",
            improvements="",
            created_time="2026-07-01T00:00:00Z",
            category_options=["research"],
        )
        source = real_source_row(
            SOURCE_ID,
            name="real item",
            categories=[RESEARCH_PROJECT_ID],
            learnings="consistent with p-bias",
        )

        class ConnectorSnapshotClient(FakeClient):
            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

        client = ConnectorSnapshotClient([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "real_profile.json"
            state_path = tmp_path / "state.json"
            record = {
                **dismissed_record(),
                "category": "research",
                "name": "real item",
                "fingerprint": workflow.candidate_fingerprint(snapshot),
            }
            self.write_json(config_path, real_config())
            self.write_json(
                state_path,
                {
                    "batch": [{**snapshot.to_state(), "number": 1}],
                    "dismissed": [record],
                    "moved": [],
                    "skipped": [],
                    "awaiting_done_confirm": True,
                },
            )
            args = argparse.Namespace(config=config_path, state=state_path)

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                workflow.command_confirm(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [])
        self.assertIn("changed after dismissal", updated["needs_review"][0]["needs_review"])

    def test_remove_sources_rejects_dismissed_without_done_confirm_path(self):
        client = FakeClient([])
        state = {"dismissed": [dismissed_record()], "moved": [], "skipped": []}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, confirm="REMOVE_SOURCES")

            with (
                patch.object(workflow, "get_client", return_value=client),
                self.assertRaisesRegex(workflow.WorkflowError, "normal `done` -> `confirm` cleanup path"),
            ):
                workflow.command_remove_sources(args)

        self.assertEqual(client.archive_calls, [])

    def test_remove_sources_rejects_empty_cleanup_without_done_confirm_path(self):
        client = FakeClient([])
        state = {"empty_cleanup": [{}], "moved": [], "skipped": []}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, confirm="REMOVE_SOURCES")

            with (
                patch.object(workflow, "get_client", return_value=client),
                self.assertRaisesRegex(workflow.WorkflowError, "normal `done` -> `confirm` cleanup path"),
            ):
                workflow.command_remove_sources(args)

        self.assertEqual(client.archive_calls, [])

    def test_confirm_keeps_dismissed_source_when_content_changed(self):
        class ChangedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return source_row(SOURCE_ID, name="changed item", learnings="new")
                return super().retrieve_page(page_id)

        client = ChangedSourceClient([])
        state = {"dismissed": [dismissed_record()], "moved": [], "skipped": [], "awaiting_done_confirm": True}

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(len(updated["dismissed"]), 1)
        self.assertIn("changed after dismissal", updated["needs_review"][0]["needs_review"])

    def test_done_waits_for_confirmation_without_finalizing_sources(self):
        client = FakeClient([ledger_page()])
        state = {"moved": [moved_record()], "skipped": []}

        updated = self.run_with_files(client, state, workflow.command_done)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(len(updated["moved"]), 1)

    def test_empty_cleanup_waits_for_done_then_confirm(self):
        candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        record = {
            "action": "empty-pending-cleanup",
            "status": "pending-removal",
            "batch": 1,
            "session_id": "session-1",
            "operation_id": "empty-op",
            "category": "alpha",
            "name_hint": candidate.name,
            "source_page_id": SOURCE_ID,
            "source_url": candidate.source_url,
            "fingerprint": workflow.candidate_fingerprint(candidate),
        }
        client = FakeClient([])

        done_state = self.run_with_files(
            client,
            {"empty_cleanup": [record], "skipped": [{"operation_id": "old-skip-op", "source_page_id": SOURCE_ID}]},
            workflow.command_done,
        )
        self.assertEqual(client.archive_calls, [])
        self.assertTrue(done_state["awaiting_done_confirm"])

        confirmed = self.run_with_files(client, done_state, workflow.command_confirm)
        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(confirmed["empty_cleanup"], [])
        self.assertFalse(confirmed["awaiting_done_confirm"])

    def test_real_confirm_keeps_empty_cleanup_when_body_was_added(self):
        original = real_status_source_row(SOURCE_ID, name="empty", category="research")
        changed = real_status_source_row(SOURCE_ID, name="empty", category="research", improvements="new note")
        candidate = workflow.real_candidate_from_notion_page(original, real_status_config())
        record = {
            "session_id": "session-1", "operation_id": "empty-op", "source_page_id": SOURCE_ID,
            "source_url": candidate.source_url, "fingerprint": workflow.candidate_fingerprint(candidate),
        }

        class ChangedClient(FakeClient):
            def retrieve_page(self, page_id):
                return changed

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(state_path, {"empty_cleanup": [record], "awaiting_done_confirm": True})
            client = ChangedClient([])
            args = argparse.Namespace(config=config_path, state=state_path)
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(args)
            result = workflow.load_json(state_path, {})
        self.assertEqual(client.archive_calls, [])
        self.assertEqual(len(result["needs_review"]), 1)
        self.assertTrue(result["awaiting_done_confirm"])

    def test_mixed_dismissed_and_empty_cleanup_rejects_alias_before_any_archive(self):
        valid_dismissed = {
            "source_page_id": "PENDING1",
            "operation_id": "dismiss-op",
            "fingerprint": "a" * 64,
            "fingerprint_version": 2,
        }
        alias_only_empty_cleanup = {
            "source_page_id": "PENDING2",
            "operation_id": "empty-op",
            "content_fingerprint": "b" * 64,
        }
        state = {"dismissed": [valid_dismissed], "empty_cleanup": [alias_only_empty_cleanup]}
        client = FakeClient([])

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(workflow, "get_client", return_value=client), \
                 patch.object(workflow, "verify_dismissed_record_for_source_removal"), \
                 patch.object(workflow, "verify_empty_cleanup_record_for_source_removal"):
                with self.assertRaises(workflow.WorkflowError):
                    workflow.finalize_source_removal(
                        real_status_config(), state, Path(tmp) / "state.json"
                    )

        self.assertEqual(client.archive_calls, [])

    def test_real_confirm_accepts_saved_content_fingerprint_field(self):
        source = real_status_source_row(
            "PENDING", name="pending item", category="research", learnings="note"
        )
        candidate = workflow.real_candidate_from_notion_page(source, real_status_config())
        record = {
            "source_page_id": "PENDING",
            "source_url": candidate.source_url,
            "category": candidate.category,
            "name": candidate.name,
            "operation_id": "dismiss-op",
            "session_id": "session-1",
            "content_fingerprint": workflow.candidate_fingerprint(candidate),
            "fingerprint_version": 2,
        }

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                return source

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "real_profile.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(state_path, {
                "dismissed": [record],
                "skipped": [],
                "awaiting_done_confirm": True,
            })
            client = SourceClient([])
            args = argparse.Namespace(config=config_path, state=state_path)

            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(args)

        self.assertEqual(client.archive_calls, ["PENDING"])


    def test_real_confirm_rejects_missing_saved_fingerprint_evidence(self):
        source = real_status_source_row(
            "PENDING", name="pending item", category="research", learnings="note"
        )
        candidate = workflow.real_candidate_from_notion_page(source, real_status_config())
        record = {
            "source_page_id": "PENDING",
            "source_url": candidate.source_url,
            "category": candidate.category,
            "name": candidate.name,
            "operation_id": "dismiss-op",
            "session_id": "session-1",
            "fingerprint_version": 2,
        }

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                return source

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "real_profile.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, real_status_config())
            self.write_json(state_path, {
                "dismissed": [record],
                "skipped": [],
                "awaiting_done_confirm": True,
            })
            client = SourceClient([])
            args = argparse.Namespace(config=config_path, state=state_path)

            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                with self.assertRaises(workflow.WorkflowError):
                    workflow.command_confirm(args)

        self.assertEqual(client.archive_calls, [])

    def test_real_dismiss_without_snapshot_requires_versioned_fingerprint(self):
        source = real_status_source_row(SOURCE_ID, name="a -> b", category="research", learnings="note")
        candidate = workflow.real_candidate_from_notion_page(source, real_status_config())
        record = {"source_page_id": SOURCE_ID, "fingerprint": workflow.candidate_fingerprint(candidate)}

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                return source

        client = SourceClient([])
        with self.assertRaises(workflow.WorkflowError):
            workflow.verify_dismissed_record_for_source_removal(real_status_config(), client, record)
        workflow.verify_dismissed_record_for_source_removal(
            real_status_config(), client, {**record, "fingerprint_version": 2}
        )

    def test_real_literal_backslash_requires_the_exact_approved_fingerprint(self):
        config = real_status_config()
        source = real_status_source_row(
            SOURCE_ID, name="literal slash", category="research", learnings=r"E[N\|.]"
        )

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                return source

        client = SourceClient([])
        current = workflow.real_candidate_from_notion_page(source, config)
        self.assertEqual(current.learnings, r"E[N\|.]")
        snapshot = workflow.Candidate.from_state(current.to_state())
        self.assertEqual(workflow.fetch_unchanged_candidate(client, snapshot, config).learnings, r"E[N\|.]")

        old_snapshot = workflow.Candidate.from_state({**current.to_state(), "learnings": "E[N|.]"})
        old_snapshot.content_fingerprint = workflow.candidate_fingerprint(old_snapshot)
        with self.assertRaises(workflow.WorkflowError):
            workflow.fetch_unchanged_candidate(client, old_snapshot, config)

        record = {
            "source_page_id": SOURCE_ID,
            "fingerprint": old_snapshot.content_fingerprint,
            "fingerprint_version": 2,
        }
        with self.assertRaises(workflow.WorkflowError):
            workflow.verify_dismissed_record_for_source_removal(config, client, record)
        workflow.verify_dismissed_record_for_source_removal(
            config, client, {**record, "fingerprint": workflow.candidate_fingerprint(current)}
        )

    def test_confirm_and_undo_ignore_completed_dismissals(self):
        config = real_status_config()
        source = real_status_source_row(SOURCE_ID, name="completed", category="research", learnings="note")
        candidate = workflow.real_candidate_from_notion_page(source, config)
        record = {
            "action": "dismissed", "source_page_id": SOURCE_ID, "source_url": candidate.source_url,
            "operation_id": "completed-op", "session_id": "session-1", "batch_id": 1,
            "batch_number": 1, "category": candidate.category, "name": candidate.name,
            "fingerprint": workflow.candidate_fingerprint(candidate), "fingerprint_version": 2,
        }

        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                return source

        for marker in ("status", "removed_list"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                config_path = Path(tmp) / "config.json"
                state_path = Path(tmp) / "state.json"
                self.write_json(config_path, config)
                completed = dict(record, status="removed") if marker == "status" else dict(record)
                state = {
                    "batch": [{**candidate.to_state(), "number": 1}], "batch_id": 1,
                    "dismissed": [completed], "removed": [] if marker == "status" else [dict(record, removed=True)],
                    "awaiting_done_confirm": True,
                }
                self.write_json(state_path, state)
                client = SourceClient([])
                with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record") as backup:
                    workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
                    updated = workflow.load_json(state_path, {})
                    with self.assertRaises(workflow.WorkflowError):
                        workflow.command_undo(argparse.Namespace(config=config_path, state=state_path, items=["1"]))
                self.assertEqual(client.archive_calls, [])
                backup.assert_not_called()
                self.assertFalse(updated["awaiting_done_confirm"])
                self.assertEqual(len(updated["removed"]), 1)
                self.assertEqual(updated["removed"][0]["source_page_id"], SOURCE_ID)

    def test_undo_never_archives_a_completed_move_target(self):
        record = moved_record()
        for marker in ("status", "removed_list"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                config_path = Path(tmp) / "config.json"
                state_path = Path(tmp) / "state.json"
                self.write_json(config_path, config())
                state = {
                    "batch": [workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB)).to_state()],
                    "batch_id": 1,
                    "moved": [dict(record, status="removed") if marker == "status" else dict(record)],
                    "removed": [] if marker == "status" else [dict(record, removed=True)],
                }
                self.write_json(state_path, state)
                client = FakeClient([ledger_page()])
                with patch.object(workflow, "get_client", return_value=client) as get_client, patch.object(workflow, "backup_record") as backup:
                    with self.assertRaises(workflow.WorkflowError):
                        workflow.command_undo(argparse.Namespace(config=config_path, state=state_path, items=["1"]))
                get_client.assert_not_called()
                backup.assert_not_called()
                self.assertEqual(client.archive_calls, [])

    def test_removed_source_evidence_blocks_another_operation_on_that_source(self):
        completed = dismissed_record()
        pending = dict(dismissed_record(), operation_id="later-dismiss-op")
        for marker in ("status", "removed_list"):
            with self.subTest(marker=marker):
                client = FakeClient([])
                updated = self.run_with_files(
                    client,
                    {
                        "dismissed": [pending, dict(completed, status="removed")] if marker == "status" else [pending],
                        "removed": [] if marker == "status" else [dict(completed, removed=True)],
                        "awaiting_done_confirm": True,
                    },
                    workflow.command_confirm,
                )
                self.assertEqual(client.archive_calls, [])
                self.assertTrue(updated["awaiting_done_confirm"])
                self.assertEqual(updated["needs_review"][0]["operation_id"], "later-dismiss-op")

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {
                "batch": [workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB)).to_state()],
                "batch_id": 1, "moved": [moved_record()], "removed": [dict(completed, removed=True)],
            })
            with patch.object(workflow, "get_client") as get_client, patch.object(workflow, "backup_record") as backup:
                with self.assertRaises(workflow.WorkflowError):
                    workflow.command_undo(argparse.Namespace(config=config_path, state=state_path, items=["1"]))
            get_client.assert_not_called()
            backup.assert_not_called()

    def test_status_removed_survives_confirm_then_blocks_remove_sources_and_undo(self):
        completed = dict(dismissed_record(), status="removed")
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {"dismissed": [completed], "awaiting_done_confirm": True})
            client = FakeClient([])
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], confirm="REMOVE_SOURCES")
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record") as backup:
                workflow.command_confirm(args)
                after_first = workflow.load_json(state_path, {})
                self.assertEqual(len(after_first.get("removed", [])), 1)
                self.assertEqual(after_first["removed"][0]["source_page_id"], SOURCE_ID)
                after_first["moved"] = [dict(moved_record(), operation_id="later-move-op")]
                after_first["awaiting_done_confirm"] = True
                self.write_json(state_path, after_first)
                workflow.command_remove_sources(args)
                workflow.command_confirm(args)
                with self.assertRaises(workflow.WorkflowError):
                    workflow.command_undo(args)
            updated = workflow.load_json(state_path, {})
            self.assertEqual(client.archive_calls, [])
            backup.assert_not_called()
            self.assertEqual(len(updated["removed"]), 1)
            self.assertTrue(updated["awaiting_done_confirm"])
            self.assertEqual(updated["needs_review"][0]["operation_id"], "later-move-op")

    def test_archive_interruption_preserves_later_uncertain_review(self):
        later = dict(dismissed_record("SECOND_PAGE"), operation_id="later-op")
        old_reason = "previous archive result unknown"

        class InterruptedClient(FakeClient):
            def archive_page(self, page_id):
                self.archive_calls.append(page_id)
                raise workflow.WorkflowError("connection dropped")

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {
                "dismissed": [dismissed_record(), later],
                "needs_review": [{"operation_id": "later-op", "source_page_id": "SECOND_PAGE",
                                  "archive_outcome_uncertain": True, "needs_review": old_reason}],
                "awaiting_done_confirm": True,
            })
            client = InterruptedClient([])
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})
            self.assertEqual(client.archive_calls, [SOURCE_ID])
            later_review = [item for item in updated["needs_review"] if item.get("operation_id") == "later-op"]
            self.assertEqual(len(later_review), 1)
            self.assertTrue(later_review[0]["archive_outcome_uncertain"])
            self.assertEqual(later_review[0]["needs_review"], old_reason)
            updated["dismissed"] = [later]
            updated["needs_review"] = later_review
            self.write_json(state_path, updated)
            client.archive_calls.clear()
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            retried = workflow.load_json(state_path, {})
            self.assertEqual(client.archive_calls, [])
            self.assertTrue(retried["needs_review"][0]["archive_outcome_uncertain"])

    def test_confirm_keeps_changed_empty_cleanup_source(self):
        candidate = workflow.Candidate.from_notion_page(source_row(SOURCE_ID, name="empty item"))
        record = {
            "session_id": "session-1",
            "operation_id": "empty-op",
            "source_page_id": SOURCE_ID,
            "source_url": candidate.source_url,
            "fingerprint": workflow.candidate_fingerprint(candidate),
        }

        class ChangedEmptyClient(FakeClient):
            def retrieve_page(self, page_id):
                return source_row(SOURCE_ID, name="empty item", learnings="now has content")

        client = ChangedEmptyClient([])
        updated = self.run_with_files(client, {"empty_cleanup": [record], "awaiting_done_confirm": True}, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(len(updated["empty_cleanup"]), 1)
        self.assertIn("unchecked or changed", updated["needs_review"][0]["needs_review"])

    def test_confirm_finalizes_checked_pending_sources_after_done(self):
        client = FakeClient([ledger_page()])
        state = {"moved": [moved_record()], "skipped": [], "awaiting_done_confirm": True}

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(client.ledger_updates, [("ledger-page-id", "removed")])
        self.assertFalse(updated["awaiting_done_confirm"])
        self.assertEqual(updated["moved"], [])
        self.assertEqual(len(updated["removed"]), 1)

    def test_old_skip_blocks_only_its_operation_not_a_new_same_source_operation(self):
        old_operation = dict(moved_record(), session_id="old-session", operation_id="old-op", batch_id=1)
        new_operation = dict(moved_record(), session_id="new-session", operation_id="new-op", batch_id=2)
        new_ledger = ledger_page(operation_id="new-op")
        new_ledger["properties"]["session_id"] = rich_text("new-session")
        new_ledger["properties"]["batch"] = rich_text("2")
        client = FakeClient([new_ledger])
        state = {
            "moved": [old_operation, new_operation],
            "skipped": [{"operation_id": "old-op", "session_id": "old-session", "batch_id": 1, "batch_number": 1, "source_page_id": SOURCE_ID}],
            "awaiting_done_confirm": True,
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / ".todo_archive" / "state.json"
            backup_dir = state_path.parent / "backups"
            backup_dir.mkdir(parents=True)
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            self.write_json(
                backup_dir / "new-session.json",
                {
                    "session_id": "new-session",
                    "records": [
                        {"action": "candidate", "batch": 2, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "moved", "session_id": "new-session", "operation_id": "new-op", "batch": 2, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual([item["operation_id"] for item in updated["removed"]], ["new-op"])
        self.assertEqual([item["operation_id"] for item in updated["needs_review"]], ["old-op"])
        self.assertEqual([item["operation_id"] for item in updated["moved"]], ["old-op"])

    def test_source_only_legacy_skip_keeps_unproven_dismiss_cleanup_pending(self):
        new_dismiss = dict(dismissed_record(), session_id="new-session", operation_id="new-dismiss-op", batch_id=2)
        state = {
            "dismissed": [new_dismiss],
            "moved": [],
            "skipped": [SOURCE_ID],
            "awaiting_done_confirm": True,
        }
        client = FakeClient([])

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "new-dismiss-op")

    def test_source_only_legacy_skip_keeps_unproven_cleanup_pending(self):
        client = FakeClient([ledger_page()])
        state = {
            "moved": [moved_record()],
            "skipped": [SOURCE_ID],
            "awaiting_done_confirm": True,
        }

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "op-1")

    def test_skip_operation_id_conflict_with_another_source_requires_review(self):
        record = dict(moved_record(), operation_id="shared-op")
        state = {
            "moved": [record],
            "skipped": [{"operation_id": "shared-op", "source_page_id": "different-source"}],
            "awaiting_done_confirm": True,
        }
        client = FakeClient([ledger_page(operation_id="shared-op")])

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "shared-op")

    def test_conflicting_backup_record_session_cannot_prove_independent_operation(self):
        record = moved_record()
        client = FakeClient([ledger_page()])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / ".todo_archive" / "state.json"
            backup_dir = state_path.parent / "backups"
            backup_dir.mkdir(parents=True)
            self.write_json(config_path, config())
            self.write_json(state_path, {"moved": [record], "skipped": [SOURCE_ID], "awaiting_done_confirm": True})
            self.write_json(
                backup_dir / "session-1.json",
                {
                    "session_id": "session-1",
                    "records": [
                        {"action": "candidate", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "moved", "session_id": "different-session", "operation_id": "op-1", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "op-1")

    def test_legacy_skip_same_operation_stays_protected_with_complete_backup_evidence(self):
        old_operation = dict(moved_record(), session_id="old-session", operation_id="old-op", batch_id=4, batch_number=1)
        state = {
            "moved": [old_operation],
            "skipped": [{"session_id": "old-session", "batch_id": 4, "batch_number": 1, "source_page_id": SOURCE_ID}],
            "awaiting_done_confirm": True,
        }
        client = FakeClient([ledger_page(operation_id="old-op")])
        client.ledger_results[0]["properties"]["session_id"] = rich_text("old-session")
        client.ledger_results[0]["properties"]["batch"] = rich_text("4")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / ".todo_archive" / "state.json"
            backup_dir = state_path.parent / "backups"
            backup_dir.mkdir(parents=True)
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            self.write_json(
                backup_dir / "old-session.json",
                {
                    "session_id": "old-session",
                    "records": [
                        {"action": "candidate", "batch": 4, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "moved", "session_id": "old-session", "operation_id": "old-op", "batch": 4, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "skipped", "session_id": "old-session", "batch": 4, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "old-op")

    def test_legacy_string_skip_association_with_skipped_backup_protects_same_operation(self):
        record = moved_record()
        state = {
            "moved": [record],
            "skipped": [SOURCE_ID],
            "legacy_skip_batch_associations": [
                {"batch_id": 1, "batch_number": 1, "source_page_id": SOURCE_ID}
            ],
            "awaiting_done_confirm": True,
        }
        client = FakeClient([ledger_page()])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / ".todo_archive" / "state.json"
            backup_dir = state_path.parent / "backups"
            backup_dir.mkdir(parents=True)
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            self.write_json(
                backup_dir / "session-1.json",
                {
                    "session_id": "session-1",
                    "records": [
                        {"action": "candidate", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "moved", "session_id": "session-1", "operation_id": "op-1", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "skipped", "session_id": "session-1", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(updated["needs_review"][0]["operation_id"], "op-1")

    def test_legacy_skip_uses_backup_operation_evidence_and_keeps_ambiguous_old_cleanup_pending(self):
        operations = [
            dict(moved_record(), session_id="session-1", operation_id="old-op-1", batch_id=1),
            dict(moved_record(), session_id="session-3", operation_id="old-op-3", batch_id=3),
            dict(moved_record(), session_id="session-2", operation_id="new-op", batch_id=2),
        ]
        new_ledger = ledger_page(operation_id="new-op")
        new_ledger["properties"]["session_id"] = rich_text("session-2")
        new_ledger["properties"]["batch"] = rich_text("2")
        client = FakeClient([new_ledger])
        state = {
            "moved": operations,
            "skipped": [
                {"batch_id": 1, "batch_number": 1, "source_page_id": SOURCE_ID},
                {"batch_id": 3, "batch_number": 1, "source_page_id": SOURCE_ID},
            ],
            "awaiting_done_confirm": True,
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / ".todo_archive" / "state.json"
            backup_dir = state_path.parent / "backups"
            backup_dir.mkdir(parents=True)
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            self.write_json(
                backup_dir / "session-1.json",
                {
                    "session_id": "session-1",
                    "records": [
                        {"action": "candidate", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "skipped", "batch": 1, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            self.write_json(
                backup_dir / "session-2.json",
                {
                    "session_id": "session-2",
                    "records": [
                        {"action": "candidate", "batch": 2, "number": 1, "source_page_id": SOURCE_ID},
                        {"action": "moved", "session_id": "session-2", "operation_id": "new-op", "batch": 2, "number": 1, "source_page_id": SOURCE_ID},
                    ],
                },
            )
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual([item["operation_id"] for item in updated["removed"]], ["new-op"])
        self.assertEqual({item["operation_id"] for item in updated["needs_review"]}, {"old-op-1", "old-op-3"})

    def test_confirm_does_not_finalize_unchecked_pending_sources(self):
        class UncheckedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return {
                        "id": SOURCE_ID,
                        "archived": False,
                        "parent": {"type": "database_id", "database_id": SOURCE_DB},
                        "properties": {
                            "完成": {"type": "checkbox", "checkbox": False},
                        },
                    }
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = UncheckedSourceClient([ledger_page()])
        state = {"moved": [], "skipped": [], "awaiting_done_confirm": True}

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(updated.get("removed"), None)

    def test_confirm_keeps_waiting_when_pending_rows_need_review(self):
        class ChangedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return source_row(SOURCE_ID, name="changed item", learnings="new")
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = ChangedSourceClient([ledger_page()])
        state = {"moved": [moved_record()], "awaiting_done_confirm": True}

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(len(updated["moved"]), 1)
        self.assertEqual(len(updated["needs_review"]), 1)

    def test_confirm_reports_mixed_result_without_completion_claim(self):
        second_id = "SECOND_PAGE"
        good = dismissed_record(SOURCE_ID)
        bad = dismissed_record(second_id)

        class MixedClient(FakeClient):
            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == second_id:
                    changed = page(second_id, SOURCE_DB)
                    changed["properties"]["Name"]["title"][0]["plain_text"] = "changed item"
                    return changed
                return super().retrieve_page(page_id)

        client = MixedClient([])
        state = {"dismissed": [good, bad], "awaiting_done_confirm": True}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            updated = self.run_with_files(client, state, workflow.command_confirm)
        text = output.getvalue()
        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual([r["source_page_id"] for r in updated["removed"]], [SOURCE_ID])
        self.assertEqual([r["source_page_id"] for r in updated["dismissed"]], [second_id])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertNotIn("confirmed", text)
        self.assertIn("finalized removals:", text)
        self.assertIn("changed after dismissal", text)
        self.assertIn("pending rows still need review", text)

    def test_confirm_keeps_review_only_state_open_without_success_word(self):
        client = FakeClient([])
        review = {"operation_id": "old-op", "needs_review": "source changed"}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            updated = self.run_with_files(
                client, {"needs_review": [review], "awaiting_done_confirm": True}, workflow.command_confirm
            )
        self.assertEqual(client.archive_calls, [])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertEqual(updated["needs_review"], [review])
        self.assertNotIn("confirmed", output.getvalue())
        self.assertIn("source changed", output.getvalue())

    def test_confirm_review_only_does_not_open_notion_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {"needs_review": [{"needs_review": "source changed"}], "awaiting_done_confirm": True})
            output = io.StringIO()
            with patch.object(workflow, "get_client") as get_client, contextlib.redirect_stdout(output):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            get_client.assert_not_called()
            self.assertTrue(workflow.load_json(state_path, {})["awaiting_done_confirm"])
            self.assertIn("source changed", output.getvalue())

    def test_confirm_saves_first_removal_when_second_archive_result_is_unknown(self):
        second_id = "SECOND_PAGE"
        first = dismissed_record(SOURCE_ID)
        second = dict(dismissed_record(second_id), operation_id="dismiss-op-2")

        class UncertainArchiveClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.read_after_failure = []
                self.failed_archive = False

            def archive_page(self, page_id):
                self.archive_calls.append(page_id)
                if page_id == second_id:
                    self.failed_archive = True
                    raise workflow.WorkflowError("connection dropped")
                return {"id": page_id}

            def retrieve_page(self, page_id):
                if page_id == second_id and self.failed_archive:
                    self.read_after_failure.append(page_id)
                return page(page_id, SOURCE_DB)

        client = UncertainArchiveClient()
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {"dismissed": [first, second], "awaiting_done_confirm": True})
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record") as backup,
                contextlib.redirect_stdout(output),
            ):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
                updated = workflow.load_json(state_path, {})
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
        self.assertEqual(client.archive_calls, [SOURCE_ID, second_id])
        self.assertEqual(client.read_after_failure, [second_id, second_id])
        self.assertEqual(backup.call_count, 1)
        self.assertEqual(backup.call_args.args[1]["source_page_id"], SOURCE_ID)
        self.assertEqual(backup.call_args.args[1]["action"], "removed")
        self.assertEqual([row["source_page_id"] for row in updated["removed"]], [SOURCE_ID])
        self.assertEqual([row["source_page_id"] for row in updated["dismissed"]], [second_id])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertTrue(updated["dismissed"][0]["archive_outcome_uncertain"])
        self.assertIn("connection dropped", updated["needs_review"][0]["needs_review"])
        self.assertIn("finalized removals:", output.getvalue())
        self.assertNotIn("confirmed", output.getvalue())

    def test_confirm_closes_after_real_http_disconnect_on_second_archive(self):
        second_id = "SECOND_PAGE"

        class HttpArchiveClient(workflow.NotionClient):
            def __init__(self, cache_path):
                super().__init__("test-token", "bottom_first", cache_path)
                self.archive_calls = []
                self.source_reads = []

            def retrieve_page(self, page_id):
                self.source_reads.append(page_id)
                return page(page_id, SOURCE_DB)

            def archive_page(self, page_id):
                self.archive_calls.append(page_id)
                return super().archive_page(page_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {
                "dismissed": [dismissed_record(SOURCE_ID), dict(dismissed_record(second_id), operation_id="dismiss-op-2")],
                "awaiting_done_confirm": True,
            })
            client = HttpArchiveClient(root / "cache.json")
            output = io.StringIO()
            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record") as backup,
                patch.object(workflow.urllib.request, "urlopen", side_effect=[
                    io.BytesIO(b'{"id":"SRC_PAGE"}'), http.client.RemoteDisconnected("connection closed")
                ]) as urlopen,
                contextlib.redirect_stdout(output),
            ):
                workflow.command_confirm(argparse.Namespace(config=config_path, state=state_path))
            updated = workflow.load_json(state_path, {})

        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(client.archive_calls, [SOURCE_ID, second_id])
        self.assertEqual(client.source_reads.count(second_id), 2)
        self.assertEqual(backup.call_count, 1)
        self.assertEqual([row["source_page_id"] for row in updated["removed"]], [SOURCE_ID])
        self.assertEqual([row["source_page_id"] for row in updated["dismissed"]], [second_id])
        self.assertTrue(updated["awaiting_done_confirm"])
        self.assertTrue(updated["needs_review"][0]["archive_outcome_uncertain"])
        self.assertIn("connection closed", updated["needs_review"][0]["needs_review"])
        self.assertNotIn("confirmed", output.getvalue())

    def test_confirm_reports_success_only_after_all_pending_and_review_clear(self):
        client = FakeClient([])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            updated = self.run_with_files(
                client, {"dismissed": [dismissed_record()], "awaiting_done_confirm": True}, workflow.command_confirm
            )
        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertFalse(updated["awaiting_done_confirm"])
        self.assertEqual(updated.get("needs_review", []), [])
        self.assertIn("confirmed", output.getvalue())

    def test_status_shows_done_confirmation_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            self.write_json(state_path, {"awaiting_done_confirm": True})
            args = argparse.Namespace(state=state_path)
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                workflow.command_status(args)

            self.assertIn("awaiting done confirm: True", output.getvalue())

    def test_check_reports_clean_local_state_without_pending_notions_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {"batch": [], "moved": [], "skipped": []})
            args = argparse.Namespace(config=config_path, state=state_path)
            output = io.StringIO()

            with patch.object(workflow, "preflight"), patch.object(workflow, "get_client") as get_client:
                with contextlib.redirect_stdout(output):
                    workflow.command_check(args)

            get_client.assert_not_called()
            rendered = output.getvalue()
            self.assertIn("schema: ok", rendered)
            self.assertIn("pending safety: ok", rendered)

    def test_check_reports_pending_needs_review(self):
        class ChangedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return source_row(SOURCE_ID, name="changed item", learnings="new")
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, {"moved": [moved_record()]})
            args = argparse.Namespace(config=config_path, state=state_path)
            output = io.StringIO()

            with patch.object(workflow, "preflight"), patch.object(workflow, "get_client", return_value=ChangedSourceClient([ledger_page()])):
                with contextlib.redirect_stdout(output):
                    workflow.command_check(args)

            self.assertIn("pending safety: 1 needs-review", output.getvalue())

    def test_undo_rejects_forged_target_not_present_in_ledger(self):
        client = FakeClient([ledger_page(target_id=TARGET_ID)])
        state = {"batch_id": 1, "batch": [{}], "moved": [moved_record(target_id="FAKE_CREATED_TARGET_PAGE_ID")]}

        with self.assertRaises(workflow.WorkflowError):
            self.run_with_files(client, state, workflow.command_undo)

        self.assertEqual(client.archive_calls, [])

    def test_undo_archives_target_when_ledger_and_scope_match(self):
        client = FakeClient([ledger_page()])
        state = {"batch_id": 1, "batch": [{}], "moved": [moved_record()]}

        updated = self.run_with_files(client, state, workflow.command_undo)

        self.assertEqual(client.archive_calls, [TARGET_ID])
        self.assertEqual(updated["moved"], [])
        self.assertEqual(len(updated["undone"]), 1)

    def test_real_undo_does_not_archive_cross_scope_target(self):
        class CrossScopeTargetClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return page(SOURCE_ID, SOURCE_DB)
                if compact == TARGET_ID:
                    return page(TARGET_ID, "WRONG_ARCHIVE_DB")
                return page(compact, "unexpected-database")

            def retrieve_archive_tables_content(self, _page_id):
                return (
                    '<details><summary>alpha</summary>'
                    f'<database url="https://example.invalid/notion/{TARGET_DB}" inline="true" '
                    'data-source-url="collection://TARGET_DS">alpha</database></details>'
                )

        client = CrossScopeTargetClient([])
        config_data = real_config()
        config_data["archive_tables"]["alpha"] = "alpha"
        state = {"batch_id": 1, "batch": [{}], "moved": [moved_record(target_id=TARGET_ID)]}
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "real_profile.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, config_data)
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"])
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                with self.assertRaises(workflow.WorkflowError):
                    workflow.command_undo(args)

        self.assertEqual(client.archive_calls, [])

    def test_real_undo_accepts_metadata_proven_target_scope_without_content_recheck(self):
        class ValidTargetClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return page(SOURCE_ID, SOURCE_DB)
                if compact == TARGET_ID:
                    target = page(TARGET_ID, TARGET_DB)
                    target["properties"]["Name"] = {"type": "title", "title": [{"plain_text": "changed archive content"}]}
                    return target
                return page(compact, "unexpected-database")

            def retrieve_database_identity(self, database_id):
                return {"object": "database", "id": database_id, "data_sources": [{"id": "TARGET_DS"}]}

            def retrieve_archive_tables_content(self, _page_id):
                return (
                    '<details><summary>alpha</summary>'
                    f'<database url="https://example.invalid/notion/{TARGET_DB}" inline="true" '
                    'data-source-url="collection://TARGET_DS">alpha</database></details>'
                )

        client = ValidTargetClient([])
        config_data = real_config()
        config_data["archive_tables"]["alpha"] = "alpha"
        state = {"batch_id": 1, "batch": [{}], "moved": [moved_record(target_id=TARGET_ID)]}
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "real_profile.json"
            state_path = Path(tmp) / "state.json"
            self.write_json(config_path, config_data)
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"])
            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"):
                workflow.command_undo(args)

        self.assertEqual(client.archive_calls, [TARGET_ID])

    def test_ok_can_reapply_same_batch_number_after_undo(self):
        source_candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        op_id = workflow.operation_id("session-1", SOURCE_ID, 1)
        old_record = dict(moved_record(), operation_id=op_id)
        client = FakeClient([])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, {"source_database_id": SOURCE_DB, "target_databases": {"alpha": TARGET_DB}})
            self.write_json(
                state_path,
                {
                    "batch_id": 1,
                    "batch": [source_candidate.to_state()],
                    "moved": [old_record],
                    "undone": [old_record],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)
            output = io.StringIO()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_ok(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(len(client.created_archive_rows), 1)
        self.assertEqual(client.created_archive_rows[0][0], TARGET_DB)
        self.assertEqual(len(updated["moved"]), 2)
        self.assertEqual(updated["moved"][-1]["source_page_id"], SOURCE_ID)
        self.assertNotEqual(updated["moved"][-1]["operation_id"], op_id)
        self.assertIn("Batch complete.", output.getvalue())

    def test_ok_prompts_next_when_batch_is_complete(self):
        source_candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        client = FakeClient([])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, {"source_database_id": SOURCE_DB, "target_databases": {"alpha": TARGET_DB}})
            self.write_json(
                state_path,
                {
                    "batch_id": 1,
                    "batch": [source_candidate.to_state()],
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)
            output = io.StringIO()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_ok(args)

        self.assertIn("Batch complete.", output.getvalue())
        self.assertIn("Reply `next`", output.getvalue())
        self.assertIn("You can still reply `undo N`", output.getvalue())

    def test_skip_records_current_batch_pointer_and_prompts_next_when_complete(self):
        source_candidate = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            self.write_json(
                state_path,
                {
                    "batch_id": 4,
                    "batch": [source_candidate.to_state()],
                    "moved": [],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            args = argparse.Namespace(state=state_path, items=["1"])
            output = io.StringIO()

            with (
                patch.object(workflow, "ensure_backup_session", return_value="session-1"),
                patch.object(workflow, "backup_record") as backup_record,
                patch.object(workflow, "get_client") as get_client,
                patch.object(workflow, "utc_now", create=True, return_value=datetime(2026, 10, 29, 12, tzinfo=timezone.utc)) as utc_now,
                contextlib.redirect_stdout(output),
            ):
                workflow.command_skip(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(
            updated["skipped"],
            [{
                "batch_id": 4,
                "batch_number": 1,
                "operation_id": workflow.operation_id("session-1", SOURCE_ID, 1),
                "session_id": "session-1",
                "source_page_id": SOURCE_ID,
                "skipped_at": "2026-10-29T12:00:00Z",
            }],
        )
        utc_now.assert_called_once_with()
        get_client.assert_not_called()
        backup_record.assert_called_once()
        backup_payload = backup_record.call_args.args[1]
        self.assertEqual(backup_payload["action"], "skipped")
        self.assertEqual(backup_payload["source_page_id"], SOURCE_ID)
        self.assertEqual(backup_payload["skipped_at"], "2026-10-29T12:00:00Z")
        self.assertEqual(backup_payload["operation_id"], workflow.operation_id("session-1", SOURCE_ID, 1))
        self.assertIn("skip 1: [alpha] moved item", output.getvalue())
        self.assertIn("Batch complete.", output.getvalue())
        self.assertIn("Reply `next`", output.getvalue())

    def test_expired_skip_does_not_reopen_an_already_skipped_active_batch_item(self):
        source = source_row(SOURCE_ID, name="still active", learnings="learned")
        candidate = workflow.Candidate.from_notion_page(source)
        class SourceClient(FakeClient):
            def retrieve_page(self, page_id):
                if workflow.notion_id(page_id) == SOURCE_ID:
                    return source
                return super().retrieve_page(page_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            state_path = root / "state.json"
            self.write_json(config_path, config())
            state = {
                "batch_id": 4,
                "batch": [candidate.to_state()],
                "moved": [],
                "skipped": [{
                    "batch_id": 4,
                    "batch_number": 1,
                    "operation_id": "skip-op",
                    "session_id": "session-1",
                    "source_page_id": SOURCE_ID,
                    "skipped_at": "2026-10-01T00:00:00Z",
                }],
                "backup_session_id": "session-1",
                "session_id": "session-1",
            }
            self.write_json(state_path, state)
            client = SourceClient([])
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], real_write_confirm=None)

            with patch.object(workflow, "get_client", return_value=client), patch.object(workflow, "backup_record"), contextlib.redirect_stdout(io.StringIO()):
                workflow.command_ok(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(client.created_archive_rows, [])
        self.assertEqual(updated["moved"], [])
        self.assertEqual(updated["skipped"][0]["skipped_at"], "2026-10-01T00:00:00Z")

    def test_undo_prompts_rehandling_of_undone_item(self):
        client = FakeClient([ledger_page()])
        state = {"batch_id": 1, "batch": [workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB)).to_state()], "moved": [moved_record()]}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, config())
            self.write_json(state_path, state)
            args = argparse.Namespace(config=config_path, state=state_path, items=["1"], confirm="REMOVE_SOURCES")
            output = io.StringIO()

            with (
                patch.object(workflow, "get_client", return_value=client),
                patch.object(workflow, "backup_record"),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_undo(args)

        self.assertIn("Batch still has unhandled items: 1", output.getvalue())
        self.assertIn("ok N", output.getvalue())

    def test_next_replaces_completed_batch_without_force(self):
        completed = workflow.Candidate.from_notion_page(page(SOURCE_ID, SOURCE_DB))
        new_candidate = workflow.Candidate(
            source_page_id="new-source-id",
            source_url="https://example.invalid/notion/new-source-id",
            name="new item",
            category="alpha",
            learnings="new",
            improvements="",
            created_time="",
        )
        old_record = dict(moved_record(), operation_id=workflow.operation_id("session-1", SOURCE_ID, 1))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            state_path = tmp_path / "state.json"
            self.write_json(config_path, {"source_database_id": SOURCE_DB, "target_databases": {"alpha": TARGET_DB}})
            self.write_json(
                state_path,
                {
                    "batch_id": 1,
                    "batch": [completed.to_state()],
                    "moved": [old_record],
                    "skipped": [],
                    "backup_session_id": "session-1",
                    "session_id": "session-1",
                },
            )
            args = argparse.Namespace(config=config_path, state=state_path, batch_size=None, move_limit=None, force=False)
            output = io.StringIO()

            with (
                patch.object(workflow, "preflight"),
                patch.object(workflow, "ensure_backup_session", return_value="session-1"),
                patch.object(workflow, "backup_active_batch"),
                patch.object(workflow, "make_batch", return_value=[new_candidate]),
                contextlib.redirect_stdout(output),
            ):
                workflow.command_next(args)

            updated = workflow.load_json(state_path, {})

        self.assertEqual(updated["batch_id"], 2)
        self.assertEqual(updated["batch"][0]["source_page_id"], "new-source-id")
        self.assertIn("new item", output.getvalue())

    def test_remove_sources_rejects_forged_target_not_present_in_ledger(self):
        client = FakeClient([ledger_page(target_id=TARGET_ID)])
        state = {"moved": [moved_record(target_id="FAKE_CREATED_TARGET_PAGE_ID")]}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(len(updated["moved"]), 1)
        self.assertEqual(len(updated["needs_review"]), 1)

    def test_remove_sources_archives_source_and_updates_verified_ledger_row(self):
        client = FakeClient([ledger_page()])
        state = {"moved": [moved_record()]}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(client.ledger_updates, [("ledger-page-id", "removed")])
        self.assertEqual(updated["moved"], [])
        self.assertEqual(len(updated["removed"]), 1)

    def test_remove_sources_rejects_unchecked_source_row(self):
        class UncheckedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return {
                        "id": SOURCE_ID,
                        "archived": False,
                        "parent": {"type": "database_id", "database_id": SOURCE_DB},
                        "properties": {
                            "完成": {"type": "checkbox", "checkbox": False},
                        },
                    }
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = UncheckedSourceClient([ledger_page()])
        state = {"moved": [moved_record()]}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(len(updated["moved"]), 1)
        self.assertEqual(len(updated["needs_review"]), 1)

    def test_remove_sources_keeps_pending_when_source_changed_after_move(self):
        class ChangedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return source_row(SOURCE_ID, name="changed item", learnings="new")
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = ChangedSourceClient([ledger_page()])
        state = {"moved": [moved_record()]}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(len(updated["moved"]), 1)
        self.assertEqual(len(updated["needs_review"]), 1)
        self.assertIn("current source content is not saved", updated["needs_review"][0]["needs_review"])

    def test_confirm_finalizes_manual_match_when_current_content_is_saved(self):
        client = FakeClient([ledger_page(action="manual-match")])
        state = {"manual_matches": [dict(moved_record(), action="manual-match")], "awaiting_done_confirm": True}

        updated = self.run_with_files(client, state, workflow.command_confirm)

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(client.ledger_updates, [("ledger-page-id", "removed")])
        self.assertEqual(updated["manual_matches"], [])
        self.assertEqual(len(updated["removed"]), 1)

    def test_remove_sources_can_finalize_ledger_pending_when_local_state_is_empty(self):
        client = FakeClient([ledger_page()])
        state = {"moved": []}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [SOURCE_ID])
        self.assertEqual(client.ledger_updates, [("ledger-page-id", "removed")])
        self.assertEqual(len(updated["removed"]), 1)
        self.assertEqual(updated["removed"][0]["source_page_id"], SOURCE_ID)

    def test_remove_sources_read_only_checks_prior_uncertain_ledger_operation(self):
        class TrackingClient(FakeClient):
            def __init__(self):
                super().__init__([ledger_page()])
                self.source_reads = []

            def retrieve_page(self, page_id):
                if page_id == SOURCE_ID:
                    self.source_reads.append(page_id)
                return super().retrieve_page(page_id)

        client = TrackingClient()
        state = {
            "moved": [],
            "needs_review": [{
                "operation_id": "op-1", "source_page_id": SOURCE_ID,
                "archive_outcome_uncertain": True, "needs_review": "previous archive result unknown",
            }],
        }
        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertGreaterEqual(len(client.source_reads), 2)
        self.assertEqual(updated.get("removed"), [])
        self.assertTrue(updated["needs_review"][0]["archive_outcome_uncertain"])
        self.assertIn("archived=false", updated["needs_review"][0]["needs_review"])

    def test_remove_sources_does_not_finalize_unchecked_ledger_pending(self):
        class UncheckedPendingClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return {
                        "id": SOURCE_ID,
                        "archived": False,
                        "parent": {"type": "database_id", "database_id": SOURCE_DB},
                        "properties": {
                            "完成": {"type": "checkbox", "checkbox": False},
                        },
                    }
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = UncheckedPendingClient([ledger_page()])
        state = {"moved": []}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(updated.get("removed"), None)

    def test_remove_sources_marks_ledger_pending_needs_review_when_target_moved(self):
        class TargetMovedClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    return page(SOURCE_ID, SOURCE_DB)
                if compact == TARGET_ID:
                    return page(TARGET_ID, "unexpected-database")
                return page(compact, "unexpected-database")

        client = TargetMovedClient([ledger_page()])
        state = {"moved": []}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(len(updated["needs_review"]), 1)

    def test_remove_sources_skips_ledger_pending_when_source_already_archived(self):
        class ArchivedSourceClient(FakeClient):
            def retrieve_page(self, page_id):
                compact = workflow.notion_id(page_id)
                if compact == SOURCE_ID:
                    archived = page(SOURCE_ID, SOURCE_DB)
                    archived["archived"] = True
                    return archived
                if compact == TARGET_ID:
                    return page(TARGET_ID, TARGET_DB)
                return page(compact, "unexpected-database")

        client = ArchivedSourceClient([ledger_page()])
        state = {"moved": []}

        updated = self.run_with_files(client, state, workflow.command_remove_sources)

        self.assertEqual(client.archive_calls, [])
        self.assertEqual(client.ledger_updates, [])
        self.assertEqual(updated.get("removed"), None)


if __name__ == "__main__":
    unittest.main()
