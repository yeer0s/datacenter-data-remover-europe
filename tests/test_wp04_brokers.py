"""Tests for WP04: broker seed build, import and contact choice.

``TestNormalise`` covers the WP04a module; later build steps extend this file
with ``TestSeedBuild`` and ``TestBrokers``.
"""

from __future__ import annotations

import collections
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from brokerrights import brokers, cli, config, db, drafting, normalise
from brokerrights.errors import UsageError

from .helpers import clean_env, human_gate_passes

ROOT = Path(__file__).resolve().parents[1]
BUILD_SEED = ROOT / "tools" / "build_seed.py"
SEED = ROOT / "data" / "brokers.seed.jsonl"
SEED_META = ROOT / "data" / "brokers.seed.meta.json"
FIXTURE = ROOT / "tests" / "fixtures" / "brokers.fixture.jsonl"
NOW = "2026-01-01T00:00:00Z"

KEEP_REPOS = {
    "delistd",
    "f-ck_data_brokers",
    "auto-identity-remove",
    "glamrock-data-brokers",
}
DROP_REPOS = {"ydr-data-brokers", "remove-your-data"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def temp_home(**env):
    """A fresh temporary working folder and a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home), **env):
            yield Path(tmp)


@contextlib.contextmanager
def database():
    """Open and migrate a database for the current ``$BR_HOME``."""
    conn = db.connect()
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


def _insert_broker(
    conn,
    broker_id,
    *,
    name=None,
    domains=("example.net",),
    country=None,
    scope="in_scope",
    enabled=1,
):
    conn.execute(
        "INSERT INTO brokers (id, name, domains_json, country, scope, scope_reason, "
        "categories_json, enabled, first_seen, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'test row', '[]', ?, ?, ?)",
        (
            broker_id,
            name or broker_id,
            json.dumps(list(domains)),
            country,
            scope,
            enabled,
            NOW,
            NOW,
        ),
    )
    return broker_id


def _insert_contact(
    conn,
    broker_id,
    kind,
    value,
    *,
    status="active",
    source="seed:delistd",
    offdomain=0,
):
    cursor = conn.execute(
        "INSERT INTO broker_contacts (broker_id, kind, value, status, source, "
        "licence, offdomain, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'MIT', ?, ?, ?)",
        (broker_id, kind, value, status, source, offdomain, NOW, NOW),
    )
    return int(cursor.lastrowid)


def _source(repo, **extra):
    licences = {
        "delistd": "MIT",
        "f-ck_data_brokers": "MIT",
        "auto-identity-remove": "MIT",
        "glamrock-data-brokers": "CC0-1.0",
        "ydr-data-brokers": "CC-BY-SA-4.0",
        "remove-your-data": "Apache-2.0",
    }
    source = {
        "repo": repo,
        "path": f"data/{repo}.md:1",
        "licence": licences.get(repo, "MIT"),
    }
    source.update(extra)
    return source


def _record(
    name,
    sources,
    *,
    domains=(),
    privacy_email=None,
    dpo_email=None,
    form_url=None,
    postal_address=None,
    country=None,
    eu_value="unknown",
    eu_reason="test",
    categories=(),
    conflicts=(),
):
    return {
        "name": name,
        "domains": list(domains),
        "privacy_email": privacy_email,
        "dpo_email": dpo_email,
        "form_url": form_url,
        "postal_address": postal_address,
        "country": country,
        "eu_relevant": {"value": eu_value, "reason": eu_reason},
        "categories": list(categories),
        "sources": list(sources),
        "conflicts": list(conflicts),
    }


def _write_jsonl(path, records):
    text = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    Path(path).write_text(text, encoding="utf-8")


def _run_build(args):
    return subprocess.run(
        [sys.executable, str(BUILD_SEED), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env=os.environ.copy(),
        timeout=300,  # FIX117: a hang fails the test
    )


def _load_seed(path):
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _six_records():
    """The six-record licence fixture used by tests 1 and 4."""
    return [
        _record(
            "Ydr Only",
            [_source("ydr-data-brokers")],
            domains=["ydr-only.example"],
            privacy_email="privacy@ydr-only.example",
        ),
        _record(
            "Ydr Delistd",
            [_source("delistd", id="keep-1"), _source("ydr-data-brokers")],
            domains=["kept.example", "ydr.example"],
            privacy_email="privacy@kept.example",
        ),
        _record(
            "Remove Auto",
            [_source("remove-your-data"), _source("auto-identity-remove")],
            domains=["remove-auto.example"],
            privacy_email="privacy@remove-auto.example",
        ),
        _record(
            "Remove Only",
            [_source("remove-your-data")],
            domains=["remove-only.example"],
            privacy_email="privacy@remove-only.example",
        ),
        _record(
            "Delistd Only",
            [_source("delistd", id="keep-2")],
            domains=["delistd-only.example"],
            privacy_email="privacy@delistd-only.example",
        ),
        _record(
            "Glamrock Only",
            [_source("glamrock-data-brokers")],
            domains=["glamrock-only.example"],
            privacy_email="privacy@glamrock-only.example",
        ),
    ]


class TestNormalise(unittest.TestCase):
    """WP04a: the copied merge helpers and the two new normalisers."""

    def test_norm_name_domain_and_personal_detection(self):
        # PLAN.md WP04 test 15.
        with clean_env():
            self.assertEqual(normalise.norm_name("  Ácme  Data "), "acme data")
            self.assertEqual(
                normalise.domain_of_email("Privacy@Mail.PT-People.example"),
                "pt-people.example",
            )
            self.assertTrue(normalise.looks_personal("joao.silva@x.example", False))
            self.assertFalse(normalise.looks_personal("privacy@x.example", False))


class TestSeedBuild(unittest.TestCase):
    """WP04b: the licence filter, field attribution, scope and shared contacts."""

    def test_licence_filter_drops_touched_fields_and_unknown_repo_stops(self):
        # PLAN.md WP04 test 1.
        with temp_home() as tmp:
            source = tmp / "merged.jsonl"
            output = tmp / "seed.jsonl"
            _write_jsonl(source, _six_records())

            result = _run_build(["--in", str(source), "--out", str(output)])
            self.assertEqual(result.returncode, 0, result.stderr)

            seed = _load_seed(output)
            self.assertEqual(len(seed), 4)
            by_name = {record["name"]: record for record in seed}
            self.assertEqual(
                set(by_name),
                {"Ydr Delistd", "Remove Auto", "Delistd Only", "Glamrock Only"},
            )

            for name in ("Ydr Delistd", "Remove Auto"):
                with self.subTest(name=name):
                    record = by_name[name]
                    self.assertTrue(record["dropped_touched"])
                    self.assertEqual(
                        [c for c in record["contacts"] if c["kind"] == "privacy_email"],
                        [],
                    )

            for name in ("Delistd Only", "Glamrock Only"):
                with self.subTest(name=name):
                    record = by_name[name]
                    self.assertFalse(record["dropped_touched"])
                    self.assertEqual(
                        [
                            c["value"]
                            for c in record["contacts"]
                            if c["kind"] == "privacy_email"
                        ],
                        [f"privacy@{record['domains'][0]}"],
                    )

            unknown = tmp / "unknown.jsonl"
            _write_jsonl(
                unknown,
                [_record("Optery Only", [_source("optery")], domains=["optery.example"])],
            )
            result = _run_build(
                ["--in", str(unknown), "--out", str(tmp / "unknown-seed.jsonl")]
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("optery", result.stderr.lower())

    def test_real_seed_has_only_keep_list_sources(self):
        # PLAN.md WP04 test 2.
        with temp_home():
            seed = _load_seed(SEED)
            self.assertGreater(len(seed), 0)
            for record in seed:
                for source in record["sources"]:
                    self.assertIn(source["repo"], KEEP_REPOS, record["id"])
                    self.assertNotIn(source["repo"], DROP_REPOS, record["id"])

    def test_real_seed_has_no_personal_looking_email(self):
        # PLAN.md WP04 test 3.
        with temp_home():
            for record in _load_seed(SEED):
                for contact in record["contacts"]:
                    if contact["kind"] in ("privacy_email", "dpo_email"):
                        self.assertFalse(
                            normalise.looks_personal(contact["value"], False),
                            (record["id"], contact["value"]),
                        )

    def test_two_builds_are_byte_identical(self):
        # PLAN.md WP04 test 4.
        with temp_home() as tmp:
            source = tmp / "merged.jsonl"
            _write_jsonl(source, _six_records())
            first = tmp / "first.jsonl"
            second = tmp / "second.jsonl"

            for output in (first, second):
                result = _run_build(["--in", str(source), "--out", str(output)])
                self.assertEqual(result.returncode, 0, result.stderr)

            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(
                json.loads((tmp / "first.meta.json").read_text(encoding="utf-8")),
                json.loads((tmp / "second.meta.json").read_text(encoding="utf-8")),
            )

    def test_field_attribution_keeps_only_kept_repo_values(self):
        # PLAN.md WP04 test 9 (M14, N18).
        base_record = _record(
            "Attribution",
            [_source("delistd", id="attr-1"), _source("ydr-data-brokers")],
            domains=["x.example", "y.example"],
            privacy_email="a@x.example",
            dpo_email="c@y.example",
            conflicts=[
                {
                    "field": "privacy_email",
                    "values": [
                        {"value": "b@x.example", "sources": ["delistd"]}
                    ],
                }
            ],
        )
        form_record = _record(
            "Form Attribution",
            [_source("delistd", id="attr-2"), _source("ydr-data-brokers")],
            domains=["x.example"],
            form_url="https://X.example/OptOut",
            conflicts=[
                {
                    "field": "form_url",
                    "values": [
                        {
                            "value": "https://x.example/optout",
                            "sources": ["delistd"],
                        }
                    ],
                }
            ],
        )
        platform_record = _record(
            "Platform Form",
            [_source("delistd", id="attr-3"), _source("ydr-data-brokers")],
            domains=["platform.example"],
            form_url="https://forms.onetrust.com/abc",
            conflicts=[
                {
                    "field": "form_url",
                    "values": [
                        {
                            "value": "https://forms.onetrust.com/abc",
                            "sources": ["delistd"],
                        }
                    ],
                }
            ],
        )

        with temp_home() as tmp:
            source = tmp / "merged.jsonl"
            output = tmp / "seed.jsonl"
            _write_jsonl(source, [base_record, form_record, platform_record])
            result = _run_build(["--in", str(source), "--out", str(output)])
            self.assertEqual(result.returncode, 0, result.stderr)

            seed = {record["id"]: record for record in _load_seed(output)}
            record = seed["attr-1"]
            contacts = {contact["kind"]: contact for contact in record["contacts"]}
            self.assertEqual(contacts["privacy_email"]["value"], "b@x.example")
            self.assertEqual(contacts["privacy_email"]["status"], "active")
            self.assertNotIn("dpo_email", contacts)
            self.assertEqual(record["domains"], ["x.example"])
            self.assertNotIn(
                "c@y.example", [contact["value"] for contact in record["contacts"]]
            )

            form = seed["attr-2"]
            form_contacts = {
                contact["kind"]: contact for contact in form["contacts"]
            }
            self.assertEqual(
                form_contacts["form_url"]["value"], "https://X.example/OptOut"
            )
            self.assertEqual(form["domains"], ["x.example"])

            platform = seed["attr-3"]
            self.assertEqual(platform["domains"], [])

            # The extra flat alternate-address entry and the note-only entry
            # are both ignored; the output is the same record.
            noisy_record = dict(base_record)
            noisy_record["conflicts"] = [
                {"field": "privacy_email", "note": "a note only"},
                {
                    "field": "privacy_email_alt",
                    "value": "d@x.example",
                    "sources": ["delistd"],
                },
                *base_record["conflicts"],
            ]
            noisy_source = tmp / "noisy.jsonl"
            noisy_output = tmp / "noisy-seed.jsonl"
            _write_jsonl(noisy_source, [noisy_record])
            result = _run_build(
                ["--in", str(noisy_source), "--out", str(noisy_output)]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            noisy = _load_seed(noisy_output)[0]
            self.assertEqual(noisy, record)

    def test_real_seed_harte_hanks_uses_attributed_value(self):
        # PLAN.md WP04 test 10 (M14).
        with temp_home():
            seed = _load_seed(SEED)
            harte = [record for record in seed if record["name"] == "Harte Hanks"]
            self.assertEqual(len(harte), 1)
            values = [contact["value"] for contact in harte[0]["contacts"]]
            self.assertIn("privacychoices@hartehanks.com", values)
            self.assertNotIn("privacy@hartehanks.com", values)
            self.assertTrue(harte[0]["dropped_touched"])

            meta = json.loads(SEED_META.read_text(encoding="utf-8"))
            self.assertEqual(meta["dropped_touched_records"], 410)

    def test_scope_strings_and_excluded_categories(self):
        # PLAN.md WP04 test 11 (m8, E10).
        with temp_home() as tmp:
            seed = _load_seed(SEED)
            scopes = collections.Counter(record["scope"] for record in seed)
            self.assertEqual(scopes["in_scope"], 214)
            self.assertEqual(scopes["excluded"], 0)
            self.assertTrue(
                any(
                    "financial-b2b" in record["categories"]
                    for record in seed
                    if record["scope"] == "in_scope"
                )
            )

            boolean_source = tmp / "boolean.jsonl"
            _write_jsonl(
                boolean_source,
                [
                    _record(
                        "Boolean Scope",
                        [_source("delistd", id="bool-1")],
                        domains=["bool.example"],
                        eu_value=True,
                    )
                ],
            )
            result = _run_build(
                ["--in", str(boolean_source), "--out", str(tmp / "boolean-seed.jsonl")]
            )
            self.assertEqual(result.returncode, 1)

            excluded_source = tmp / "excluded.jsonl"
            excluded_output = tmp / "excluded-seed.jsonl"
            _write_jsonl(
                excluded_source,
                [
                    _record(
                        "Device Id Only",
                        [_source("delistd", id="device-1")],
                        domains=["device.example"],
                        eu_value="true",
                        eu_reason="EU device identifiers only",
                        categories=["device-id-only"],
                    )
                ],
            )
            result = _run_build(
                ["--in", str(excluded_source), "--out", str(excluded_output)]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_load_seed(excluded_output)[0]["scope"], "excluded")

    def test_shared_email_addresses_are_flagged_on_every_record(self):
        # PLAN.md WP04 test 12 (M12).
        with temp_home() as tmp:
            source = tmp / "merged.jsonl"
            output = tmp / "seed.jsonl"
            _write_jsonl(
                source,
                [
                    _record(
                        "Shared One",
                        [_source("delistd", id="share-a")],
                        domains=["shared.example"],
                        dpo_email="DPO@Shared.example",
                    ),
                    _record(
                        "Shared Two",
                        [_source("delistd", id="share-b")],
                        domains=["shared.example"],
                        dpo_email="dpo@shared.example",
                    ),
                ],
            )
            result = _run_build(["--in", str(source), "--out", str(output)])
            self.assertEqual(result.returncode, 0, result.stderr)

            seed = {record["id"]: record for record in _load_seed(output)}
            first = seed["share-a"]["contacts"][0]
            second = seed["share-b"]["contacts"][0]
            self.assertEqual(first["kind"], "dpo_email")
            self.assertEqual(second["kind"], "dpo_email")
            self.assertEqual(first["shared_with"], ["share-b"])
            self.assertEqual(second["shared_with"], ["share-a"])

            meta = json.loads((tmp / "seed.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["shared_contacts"], 2)


class TestBrokers(unittest.TestCase):
    """WP04c: import, contact choice, eligibility, plan order and the CLI."""

    def test_pick_contact_prefers_dpo_and_skips_unusable(self):
        # PLAN.md WP04 test 5.
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, FIXTURE)

                pt = brokers.pick_contact(conn, "d-pt-people-example")
                self.assertIsNotNone(pt)
                self.assertEqual(pt["kind"], "dpo_email")
                self.assertEqual(pt["value"], "dpo@pt-people.example")

                de = brokers.pick_contact(conn, "d-de-adr-example")
                self.assertIsNotNone(de)
                self.assertEqual(de["kind"], "privacy_email")
                self.assertEqual(de["value"], "privacy@de-adr.example")

                # A DPO address marked off-domain is skipped in favour of an
                # on-domain privacy address.
                _insert_broker(
                    conn, "pick-offdomain", domains=("offdomain.example",)
                )
                _insert_contact(
                    conn,
                    "pick-offdomain",
                    "dpo_email",
                    "dpo@elsewhere.example",
                    offdomain=1,
                )
                _insert_contact(
                    conn,
                    "pick-offdomain",
                    "privacy_email",
                    "privacy@offdomain.example",
                )
                chosen = brokers.pick_contact(conn, "pick-offdomain")
                self.assertEqual(chosen["kind"], "privacy_email")
                self.assertEqual(chosen["value"], "privacy@offdomain.example")

                self.assertIsNone(brokers.pick_contact(conn, "d-fr-mkt-example"))

    def test_plan_order_puts_a_pt_broker_first_for_a_pt_subject(self):
        # PLAN.md WP04 test 6.
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, FIXTURE)
                rows = conn.execute("SELECT * FROM brokers").fetchall()

        ordered = brokers.plan_order(rows, "PT")
        ids = [row["id"] for row in ordered]
        self.assertEqual(ids[0], "d-pt-people-example")
        self.assertEqual(ordered[0]["country"], "PT")
        self.assertLess(
            ids.index("d-pt-people-example"), ids.index("d-pt-alias-example")
        )
        self.assertLess(
            ids.index("d-pt-alias-example"), ids.index("d-es-lists-example")
        )

    def test_import_twice_is_idempotent_and_keeps_human_contacts(self):
        # PLAN.md WP04 test 7.
        with temp_home():
            with database() as conn:
                first = brokers.import_seed(conn, FIXTURE)
                self.assertEqual(first["brokers_added"], 9)
                contacts_before = conn.execute(
                    "SELECT COUNT(*) FROM broker_contacts"
                ).fetchone()[0]

                _insert_contact(
                    conn,
                    "d-pt-people-example",
                    "privacy_email",
                    "privacy2@pt-people.example",
                    source="human",
                )
                human_id = conn.execute(
                    "SELECT id FROM broker_contacts WHERE value = ?",
                    ("privacy2@pt-people.example",),
                ).fetchone()[0]

                second = brokers.import_seed(conn, FIXTURE)
                self.assertEqual(second["brokers_added"], 0)
                self.assertEqual(second["contacts_added"], 0)

                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM brokers").fetchone()[0], 9
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM broker_contacts"
                    ).fetchone()[0],
                    contacts_before + 1,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM broker_contacts WHERE value = ?",
                        ("privacy2@pt-people.example",),
                    ).fetchone()[0],
                    1,
                )
                human = conn.execute(
                    "SELECT status, source FROM broker_contacts WHERE id = ?",
                    (human_id,),
                ).fetchone()
                self.assertEqual(human["status"], "active")
                self.assertEqual(human["source"], "human")

    def test_include_under_agent_exits_30(self):
        # PLAN.md WP04 test 8.
        with temp_home(BR_AGENT="1"):
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["--json", "brokers", "include", "d-pt-people-example"])
        self.assertEqual(code, 30)

    def test_add_broker_is_human_only_and_checks_domains(self):
        # PLAN.md WP04 test 13.
        add_args = [
            "--json",
            "brokers",
            "add",
            "--name",
            "New Broker",
            "--domain",
            "new-broker.example",
            "--email",
            "privacy@new-broker.example",
            "--evidence-url",
            "https://new-broker.example/privacy",
            "--country",
            "PT",
        ]
        with temp_home(BR_AGENT="1"):
            with database():
                pass
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(add_args)
            self.assertEqual(code, 30)
            with database() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM brokers").fetchone()[0], 0
                )

        with temp_home():
            with database():
                pass
            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(add_args)
            self.assertEqual(code, 0)

            with database() as conn:
                row = conn.execute(
                    "SELECT * FROM brokers WHERE id = 'h-new-broker-example'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["scope"], "in_scope")
                self.assertEqual(row["enabled"], 1)
                contact = conn.execute(
                    "SELECT * FROM broker_contacts WHERE broker_id = ?",
                    ("h-new-broker-example",),
                ).fetchone()
                self.assertEqual(contact["kind"], "privacy_email")
                self.assertEqual(contact["status"], "active")
                self.assertEqual(contact["source"], "human")
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM receipts WHERE kind = 'human_decision'"
                    ).fetchone()[0],
                    1,
                )
                cfg = config.load_config()
                eligible = {
                    item["id"] for item in brokers.eligible_brokers(conn, cfg)
                }
                self.assertIn("h-new-broker-example", eligible)

            duplicate = [
                "--json",
                "brokers",
                "add",
                "--name",
                "Duplicate Broker",
                "--domain",
                "new-broker.example",
                "--email",
                "privacy@new-broker.example",
                "--evidence-url",
                "https://new-broker.example/privacy",
            ]
            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(duplicate)
            self.assertEqual(code, 2)

            wrong_domain = [
                "--json",
                "brokers",
                "add",
                "--name",
                "Wrong Domain",
                "--domain",
                "other.example",
                "--email",
                "privacy@new-broker.example",
                "--evidence-url",
                "https://other.example/privacy",
            ]
            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(wrong_domain)
            self.assertEqual(code, 2)

    def test_include_enables_and_releases_an_upstream_broker(self):
        # PLAN.md WP04 test 14 (B5).
        with temp_home():
            with database() as conn:
                _insert_broker(
                    conn,
                    "b-upstream",
                    name="Upstream Broker",
                    domains=("upstream.example",),
                    country="DE",
                    scope="unknown_scope",
                    enabled=0,
                )
                contact_id = _insert_contact(
                    conn,
                    "b-upstream",
                    "privacy_email",
                    "privacy@upstream.example",
                    status="quarantined",
                    source="upstream:delistd",
                )
                conn.execute(
                    "INSERT INTO human_tasks (kind, broker_id, payload_json, status, "
                    "created_at) VALUES ('new_broker', 'b-upstream', '{}', 'open', ?)",
                    (NOW,),
                )

            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(["--json", "brokers", "include", "b-upstream"])
            self.assertEqual(code, 0)

            with database() as conn:
                broker = conn.execute(
                    "SELECT * FROM brokers WHERE id = 'b-upstream'"
                ).fetchone()
                self.assertEqual(broker["enabled"], 1)
                self.assertEqual(broker["scope"], "in_scope")
                self.assertEqual(broker["scope_reason"], "human include")

                contact = conn.execute(
                    "SELECT status FROM broker_contacts WHERE id = ?", (contact_id,)
                ).fetchone()
                self.assertEqual(contact["status"], "active")

                released = conn.execute(
                    "SELECT COUNT(*) FROM list_health_events "
                    "WHERE broker_id = 'b-upstream' AND kind = 'released'"
                ).fetchone()[0]
                self.assertEqual(released, 1)

                task = conn.execute(
                    "SELECT status FROM human_tasks WHERE broker_id = 'b-upstream' "
                    "AND kind = 'new_broker'"
                ).fetchone()
                self.assertEqual(task["status"], "done")

                cfg = config.load_config()
                eligible = {
                    item["id"] for item in brokers.eligible_brokers(conn, cfg)
                }
                self.assertIn("b-upstream", eligible)

    def test_import_is_human_only_and_keeps_human_decisions(self):
        # PLAN.md WP04 test 16 (E2).
        with temp_home(BR_AGENT="1"):
            with database():
                pass
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(
                    ["--json", "brokers", "import", "--file", str(FIXTURE)]
                )
            self.assertEqual(code, 30)
            with database() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM brokers").fetchone()[0], 0
                )

            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["--json", "brokers", "import"])
            self.assertEqual(code, 30)

        with temp_home():
            with database():
                pass
            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(
                        ["--json", "brokers", "import", "--file", str(FIXTURE)]
                    )
            self.assertEqual(code, 0)
            with database() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM brokers").fetchone()[0], 9
                )

            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(
                    ["--json", "brokers", "disable", "d-es-lists-example"]
                )
            self.assertEqual(code, 0)

            with human_gate_passes():
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(
                        ["--json", "brokers", "import", "--file", str(FIXTURE)]
                    )
            self.assertEqual(code, 0)

            with database() as conn:
                row = conn.execute(
                    "SELECT enabled FROM brokers WHERE id = 'd-es-lists-example'"
                ).fetchone()
                self.assertEqual(row["enabled"], 0)
                cfg = config.load_config()
                eligible = {
                    item["id"] for item in brokers.eligible_brokers(conn, cfg)
                }
                self.assertNotIn("d-es-lists-example", eligible)


class TestScopeGroups(unittest.TestCase):
    """Feature A (FIX10): ``eu`` / ``international`` groups, ``only``, summary."""

    @staticmethod
    def _cfg(**scope):
        base = {"include_unknown": False, "include_non_eu": False,
                "international": False, "only": []}
        base.update(scope)
        return {"scope": base}

    def _populate(self, conn):
        for broker_id, country in (
            ("b-pt", "PT"), ("b-no", "NO"), ("b-gb", "GB"), ("b-ch", "CH"),
            ("b-none", None),
        ):
            _insert_broker(conn, broker_id, country=country)

    def test_group_follows_the_country_field_only(self):
        for country, group in (
            ("PT", "eu"), ("DE", "eu"), ("NO", "eu"), ("IS", "eu"),
            ("GB", "international"), ("CH", "international"),
            (None, "unclassified"), ("", "unclassified"),
        ):
            with self.subTest(country=country):
                self.assertEqual(
                    brokers.broker_group({"country": country, "name": "Eu Name"}),
                    group,
                )

    def test_source_region_eu_without_a_country_is_eu(self):
        reason = "delistd region=eu"
        for row, group in (
            ({"country": None, "scope_reason": reason}, "eu"),
            ({"country": "", "scope_reason": reason}, "eu"),
            ({"country": None, "scope_reason": "f-ck 'only' = ['eu']"}, "eu"),
            ({"country": None, "scope_reason": "f-ck 'only' = ['uk']"}, "unclassified"),
            ({"country": None, "scope_reason": "domain melissa.de has EU/EEA/UK/CH TLD .de"},
             "unclassified"),
            ({"country": None, "scope_reason": reason + " extra"}, "unclassified"),
            ({"country": None, "scope_reason": ""}, "unclassified"),
            ({"country": None}, "unclassified"),
            ({"country": "GB", "scope_reason": reason}, "international"),
            ({"country": "PT", "scope_reason": "other"}, "eu"),
        ):
            with self.subTest(row=row):
                self.assertEqual(brokers.broker_group(row), group)

    def test_region_eu_broker_is_eligible_and_counted_in_the_eu_group(self):
        reason = "delistd region=eu"
        with temp_home():
            with database() as conn:
                self._populate(conn)
                _insert_broker(conn, "b-reg", country=None)
                _insert_broker(conn, "b-other", country=None)
                conn.execute(
                    "UPDATE brokers SET scope_reason = ? WHERE id = 'b-reg'", (reason,)
                )
                conn.execute(
                    "UPDATE brokers SET scope_reason = ? WHERE id = 'b-gb'", (reason,)
                )
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
                summary = brokers.scope_summary(conn, self._cfg())
        self.assertEqual(ids, {"b-pt", "b-no", "b-reg"})
        self.assertEqual(summary["groups"]["eu"], 3)
        self.assertEqual(summary["excluded"]["unclassified"], 2)
        self.assertEqual(summary["excluded"]["international_off"], 2)

    def test_real_seed_counts_region_eu_brokers_in_the_eu_group(self):
        records = [
            json.loads(line)
            for line in SEED.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        live = [
            r for r in records
            if r["scope"] == "in_scope" and r.get("enabled") is not False
        ]
        region_eu = [
            r for r in live
            if not r.get("country") and r["scope_reason"] in brokers.EU_REGION_REASONS
        ]
        want_eu = len(region_eu) + sum(
            1 for r in live
            if (r.get("country") or "").upper() in brokers.subjects.EU_EEA
        )
        want_unclassified = sum(
            1 for r in live
            if not r.get("country") and r["scope_reason"] not in brokers.EU_REGION_REASONS
        )
        self.assertTrue(region_eu)
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, SEED)
                summary = brokers.scope_summary(conn, self._cfg())
        self.assertEqual(summary["groups"]["eu"], want_eu)
        self.assertEqual(summary["excluded"]["unclassified"], want_unclassified)

    def test_international_off_excludes_gb_and_ch_and_on_includes_them(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                off = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
                on = {
                    b["id"]
                    for b in brokers.eligible_brokers(
                        conn, self._cfg(international=True)
                    )
                }
        self.assertEqual(off, {"b-pt", "b-no"})
        self.assertEqual(on, {"b-pt", "b-no", "b-gb", "b-ch"})

    def test_a_broker_without_a_country_is_never_eligible(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                cfg = self._cfg(international=True, include_unknown=True,
                                include_non_eu=True)
                ids = {b["id"] for b in brokers.eligible_brokers(conn, cfg)}
        self.assertNotIn("b-none", ids)

    def test_eu_key_in_config_is_an_error(self):
        for value in ("false", "true"):
            with self.subTest(value=value), temp_home() as tmp:
                home = tmp / "home"
                home.mkdir()
                (home / "config.toml").write_text(
                    f"[scope]\neu = {value}\n", encoding="utf-8"
                )
                with self.assertRaises(UsageError) as caught:
                    config.load_config()
                self.assertIn("eu group cannot be switched off", str(caught.exception))

    def test_only_must_be_a_list_of_strings(self):
        with temp_home() as tmp:
            home = tmp / "home"
            home.mkdir()
            (home / "config.toml").write_text("[scope]\nonly = 5\n", encoding="utf-8")
            with self.assertRaises(UsageError):
                config.load_config()

    def test_only_narrows_the_run(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                cfg = self._cfg(international=True, only=["b-gb", "b-pt"])
                ids = [b["id"] for b in brokers.eligible_brokers(conn, cfg)]
        self.assertEqual(ids, ["b-gb", "b-pt"])

    def test_only_with_an_unknown_id_fails_loudly(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                with self.assertRaises(UsageError) as caught:
                    brokers.eligible_brokers(conn, self._cfg(only=["b-pt", "b-nope"]))
        self.assertIn("b-nope", str(caught.exception))
        self.assertIn("unknown", str(caught.exception))

    def test_only_with_a_known_but_excluded_id_fails_loudly(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                _insert_broker(conn, "b-off", country="FR", enabled=0)
                _insert_broker(conn, "b-us", country="DE", scope="out_of_scope")
                for broker_id, reason in (
                    ("b-gb", "international"),
                    ("b-none", "no country"),
                    ("b-off", "disabled"),
                    ("b-us", "scope"),
                ):
                    with self.subTest(broker=broker_id):
                        with self.assertRaises(UsageError) as caught:
                            brokers.eligible_brokers(
                                conn, self._cfg(only=[broker_id])
                            )
                        self.assertIn(broker_id, str(caught.exception))
                        self.assertIn(reason, str(caught.exception))
                conn.execute(
                    "UPDATE brokers SET quarantine_until = '2999-01-01T00:00:00Z' "
                    "WHERE id = 'b-pt'"
                )
                with self.assertRaises(UsageError) as caught:
                    brokers.eligible_brokers(conn, self._cfg(only=["b-pt"]))
                self.assertIn("quarantine", str(caught.exception))

    def test_scope_summary_counts_groups_and_exclusions(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                _insert_broker(conn, "b-off", country="FR", enabled=0)
                _insert_broker(conn, "b-unk", country="FR", scope="unknown_scope")
                _insert_broker(conn, "b-fr", country="FR")
                summary = brokers.scope_summary(conn, self._cfg())
                narrowed = brokers.scope_summary(conn, self._cfg(only=["b-pt"]))
        self.assertEqual(summary["groups"], {"eu": 3, "international": 0})
        self.assertEqual(summary["eligible"], 3)
        self.assertEqual(
            summary["excluded"],
            {"disabled": 1, "quarantine": 0, "international_off": 2,
             "unclassified": 1, "scope": 1, "not_in_only": 0},
        )
        self.assertEqual(
            brokers.scope_summary_line(summary),
            "scope: eu=3 international=off(2 excluded) unclassified=1 excluded; "
            "not in only: 0",
        )
        self.assertEqual(narrowed["groups"]["eu"], 1)
        self.assertEqual(narrowed["excluded"]["not_in_only"], 2)

    def test_scope_summary_reports_a_bad_only_id_instead_of_raising(self):
        with temp_home():
            with database() as conn:
                self._populate(conn)
                good = brokers.scope_summary(conn, self._cfg(only=["b-pt"]))
                unknown = brokers.scope_summary(conn, self._cfg(only=["b-nope"]))
                excluded = brokers.scope_summary(conn, self._cfg(only=["b-gb"]))
        self.assertEqual(good["only_errors"], [])
        self.assertNotIn("ONLY ERROR", brokers.scope_summary_line(good))
        self.assertEqual(len(unknown["only_errors"]), 1)
        self.assertIn("b-nope", unknown["only_errors"][0])
        self.assertIn(
            " ONLY ERROR: " + unknown["only_errors"][0],
            brokers.scope_summary_line(unknown),
        )
        self.assertIn("b-gb", excluded["only_errors"][0])
        self.assertIn("ONLY ERROR", brokers.scope_summary_line(excluded))

    def test_consent_hash_changes_with_international_and_only(self):
        with temp_home() as tmp:
            home = tmp / "home"
            home.mkdir()
            target = home / "config.toml"
            hashes = set()
            for text in (
                "[scope]\n",
                "[scope]\ninternational = true\n",
                '[scope]\nonly = ["b-pt"]\n',
            ):
                target.write_text(text, encoding="utf-8")
                hashes.add(config.consent_sha256(config.load_config()))
        self.assertEqual(len(hashes), 3)

    def test_default_config_ships_the_two_keys(self):
        text = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        self.assertIn("international = false", text)
        self.assertIn("only = []", text)

    def test_a_letter_to_a_gb_broker_keeps_the_article_three_sentence(self):
        from . import test_wp07_drafting as wp07

        with wp07.temp_home():
            with wp07.database() as conn:
                subject_id = wp07._add_subject(conn)
                uk = wp07._insert_broker(
                    conn, "d-uk-search-example", "UK Search",
                    "uk-search.example", "GB", "en",
                    contact="privacy@uk-search.example",
                )
                cfg = self._cfg(international=True)
                self.assertEqual(
                    [b["id"] for b in brokers.eligible_brokers(conn, cfg)], [uk]
                )
                _subject, body = drafting.render(
                    conn,
                    {"ref": "BR-A2345672-01", "kind": "access", "language": "en",
                     "subject_id": subject_id, "parent_ref": "", "broker_id": uk},
                    dry=True,
                )
        self.assertIn(wp07.SCOPE, body)


class TestSeedDisabledByDefault(unittest.TestCase):
    """FIX8: the EDAA hub ships switched off; human choices survive a reload."""

    HUB = "d-youronlinechoices-eu"

    def test_hub_is_disabled_and_not_eligible_after_loading_the_seed(self):
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, SEED)
                row = conn.execute(
                    "SELECT enabled FROM brokers WHERE id = ?", (self.HUB,)
                ).fetchone()
                self.assertEqual(row["enabled"], 0)
                eligible = {
                    item["id"]
                    for item in brokers.eligible_brokers(conn, config.load_config())
                }
                self.assertNotIn(self.HUB, eligible)

    def test_other_seed_brokers_stay_enabled(self):
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, SEED)
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM brokers WHERE enabled = 0"
                    ).fetchone()[0],
                    1,
                )
                eligible = {
                    item["id"]
                    for item in brokers.eligible_brokers(conn, config.load_config())
                }
                self.assertTrue(eligible)

    def test_reload_keeps_what_the_human_chose(self):
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, SEED)
                other = conn.execute(
                    "SELECT id FROM brokers WHERE enabled = 1 AND scope = 'in_scope' "
                    "ORDER BY id LIMIT 1"
                ).fetchone()["id"]
                conn.execute("UPDATE brokers SET enabled = 0 WHERE id = ?", (other,))
                conn.execute("UPDATE brokers SET enabled = 1 WHERE id = ?", (self.HUB,))
                conn.commit()

                brokers.import_seed(conn, SEED)

                def enabled(broker_id):
                    return conn.execute(
                        "SELECT enabled FROM brokers WHERE id = ?", (broker_id,)
                    ).fetchone()["enabled"]

                self.assertEqual(enabled(other), 0)
                self.assertEqual(enabled(self.HUB), 1)


class TestEuRegionAndCountry(unittest.TestCase):
    """FIX21: EU region tag from any source; include / add need a country."""

    NINE = (
        "az-direct", "beleader", "d-comprarbasesdedatos-com", "d-offertegratis-com",
        "d-thetopwinners-eu", "d-vinciadesso-com", "direct100", "dmsales", "idaia",
    )

    @staticmethod
    def _cfg():
        return {"scope": {"include_unknown": False, "include_non_eu": False,
                          "international": False, "only": []}}

    def _run(self, argv):
        out = io.StringIO()
        with human_gate_passes():
            with contextlib.redirect_stdout(out):
                code = cli.main(argv)
        return code, out.getvalue()

    def test_fixture_only_eu_tag_is_eu_and_tld_guess_is_not(self):
        with temp_home():
            with database() as conn:
                for broker_id, reason in (
                    ("b-only-eu", "f-ck 'only' = ['eu']"),
                    ("b-only-uk", "f-ck 'only' = ['uk']"),
                    ("b-tld", "domain melissa.de has EU/EEA/UK/CH TLD .de"),
                ):
                    _insert_broker(conn, broker_id, country=None)
                    conn.execute(
                        "UPDATE brokers SET scope_reason = ? WHERE id = ?",
                        (reason, broker_id),
                    )
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
                summary = brokers.scope_summary(conn, self._cfg())
        self.assertEqual(ids, {"b-only-eu"})
        self.assertEqual(summary["unclassified_ids"], ["b-only-uk", "b-tld"])

    def test_multi_region_tag_with_eu_member_is_eu_and_us_alone_is_not(self):
        with temp_home():
            with database() as conn:
                for broker_id, reason in (
                    ("b-multi", "f-ck 'only' = ['eu', 'us']"),
                    ("b-us", "f-ck 'only' = ['us']"),
                    ("b-tld", "domain melissa.de has EU/EEA/UK/CH TLD .de"),
                ):
                    _insert_broker(conn, broker_id, country=None)
                    conn.execute(
                        "UPDATE brokers SET scope_reason = ? WHERE id = ?",
                        (reason, broker_id),
                    )
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
                summary = brokers.scope_summary(conn, self._cfg())
        self.assertEqual(ids, {"b-multi"})
        self.assertEqual(summary["unclassified_ids"], ["b-tld", "b-us"])
        self.assertEqual(
            brokers.broker_group({"country": None, "scope_reason": "f-ck 'only' = ['eu', 'us']"}),
            "eu",
        )
        self.assertEqual(
            brokers.broker_group({"country": None, "scope_reason": "f-ck 'only' = ['us']"}),
            "unclassified",
        )

    def test_real_seed_nine_only_eu_brokers_are_eligible_eu(self):
        with temp_home():
            with database() as conn:
                brokers.import_seed(conn, SEED)
                eligible = {b["id"]: b for b in brokers.eligible_brokers(conn, self._cfg())}
                summary = brokers.scope_summary(conn, self._cfg())
        for broker_id in self.NINE:
            with self.subTest(broker=broker_id):
                self.assertIn(broker_id, eligible)
                self.assertEqual(brokers.broker_group(eligible[broker_id]), "eu")
        self.assertNotIn("melissa-data", eligible)
        self.assertIn("melissa-data", summary["unclassified_ids"])
        for broker_id in self.NINE:
            self.assertNotIn(broker_id, summary["unclassified_ids"])

    def test_unclassified_lines_cap_at_twenty_and_name_the_command(self):
        ids = [f"b-{n:02d}" for n in range(25)]
        lines = brokers.unclassified_lines(ids)
        text = "\n".join(lines)
        self.assertIn("b-19", text)
        self.assertNotIn("b-20", text)
        self.assertIn("and 5 more", text)
        self.assertIn("python -m brokerrights brokers include <id> --country <CC>", text)
        self.assertEqual(brokers.unclassified_lines([]), [])

    def test_consent_screen_lists_unclassified_and_new_wording(self):
        from brokerrights import consent

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            consent._print_summary({
                "subject_label": "x", "identifiers_sent": ["full name"],
                "identifier_values": [], "brokers_in_scope": 0,
                "brokers_with_email": 0, "brokers_form_only": 0,
                "first_days_estimate": 0, "caps": {}, "mail_server": "m",
                "scope_flags": {"include_unknown": False, "include_non_eu": False,
                                "international": False, "only": []},
                "scope_groups": {"eu": 0, "international": 0},
                "unclassified_ids": ["b-lost"], "third_parties": [],
                "what_is_never_sent": list(consent.WHAT_IS_NEVER_SENT),
            })
        text = out.getvalue()
        self.assertIn("b-lost", text)
        self.assertIn("brokers include <id> --country <CC>", text)
        self.assertIn("needs a country", text)

    def test_include_without_a_country_warns_and_stays_ineligible(self):
        with temp_home():
            with database() as conn:
                _insert_broker(conn, "b-nocc", country=None, scope="unknown_scope", enabled=0)
            code, out = self._run(["brokers", "include", "b-nocc"])
            self.assertEqual(code, 0)
            self.assertIn(
                "WARNING: b-nocc has no country, so it stays excluded (unclassified). "
                "Re-run with --country <CC> to classify it.",
                out,
            )
            with database() as conn:
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
        self.assertNotIn("b-nocc", ids)

    def test_include_with_country_makes_the_broker_eligible_eu(self):
        with temp_home():
            with database() as conn:
                _insert_broker(conn, "b-nocc", country=None, scope="unknown_scope", enabled=0)
            code, out = self._run(["brokers", "include", "b-nocc", "--country", "de"])
            self.assertEqual(code, 0)
            self.assertNotIn("WARNING", out)
            with database() as conn:
                eligible = {b["id"]: b for b in brokers.eligible_brokers(conn, self._cfg())}
            self.assertEqual(eligible["b-nocc"]["country"], "DE")
            self.assertEqual(brokers.broker_group(eligible["b-nocc"]), "eu")
            code, _ = self._run(["brokers", "include", "b-nocc", "--country", "Germany"])
            self.assertNotEqual(code, 0)

    def test_include_keeps_an_explicit_eu_tag_without_a_country(self):
        with temp_home():
            with database() as conn:
                _insert_broker(conn, "b-tagged", country=None, scope="unknown_scope", enabled=0)
                conn.execute(
                    "UPDATE brokers SET scope_reason = ? WHERE id = 'b-tagged'",
                    ("f-ck 'only' = ['eu']",),
                )
            code, out = self._run(["brokers", "include", "b-tagged"])
            self.assertEqual(code, 0)
            self.assertNotIn("WARNING", out)
            with database() as conn:
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
        self.assertIn("b-tagged", ids)

    def test_add_without_a_country_warns_and_with_one_is_eligible(self):
        base = ["brokers", "add", "--name", "New Broker", "--domain", "new-broker.example",
                "--email", "privacy@new-broker.example",
                "--evidence-url", "https://new-broker.example/privacy"]
        with temp_home():
            with database():
                pass
            code, out = self._run(base)
            self.assertEqual(code, 0)
            self.assertIn("WARNING: h-new-broker-example has no country", out)
            with database() as conn:
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
            self.assertNotIn("h-new-broker-example", ids)

        with temp_home():
            with database():
                pass
            code, out = self._run(base + ["--country", "pt"])
            self.assertEqual(code, 0)
            self.assertNotIn("WARNING", out)
            with database() as conn:
                ids = {b["id"] for b in brokers.eligible_brokers(conn, self._cfg())}
            self.assertIn("h-new-broker-example", ids)
            code, _ = self._run(base[:4] + ["--domain", "other.example", "--email",
                                "privacy@other.example", "--evidence-url",
                                "https://other.example/p", "--country", "P1"])
            self.assertNotEqual(code, 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
