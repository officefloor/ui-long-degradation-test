"""Build the stream from its reference model (harness/oracle/hell.py + hell_scripts.py + hell_gen.py).

    .venv/bin/python -m harness.stream_build --config config.yaml          # write everything
    .venv/bin/python -m harness.stream_build --config config.yaml --check  # verify, write nothing
    ... --no-density                                                        # skip the pairwise metric
    ... --jobs 8                                                            # checks and density in parallel
    ... --to 120 --check                                                    # verify a prefix while authoring
    ... --stories                                                           # seconds: every story at every later k

Writes checkpoints.yaml (the requests, types, `mutates:`), one own spec per checkpoint under
acceptance/specs/ (its story test plus the generated scenarios), for each mutative checkpoint N
the ripple copies acceptance/specs/cpNN/ of every prior whose rendered spec changes at N, and
acceptance/DENSITY.md, the interaction density of the rules per checkpoint. Nothing is
hand-edited: a spec is a script run through the model at a checkpoint, rendered as Playwright
steps whose every expected value the model computed.

DENSITY (the pressure metric, independent of any app): two rules interact at a checkpoint when
some asserted value of that checkpoint's own spec depends on both, that is, switching both off
is not predicted by switching each off alone (both move it; or one moves it and the other
changes how). The report gives, per checkpoint, the rules in force, the interacting pairs over
the possible pairs (on screen cells and on audit lines), and for each rule the checkpoint
introduces how many earlier rules it interacts with; from MIN_DEGREE_FROM on, a new rule that
interacts with fewer than MIN_DEGREE earlier rules fails the build.

Checks (both modes; --check also refuses to write):
  - an ADDITIVE checkpoint changes no prior spec (else it is a mutation in disguise);
  - a MUTATIVE checkpoint changes at least one prior spec, and `mutates:` is derived from exactly
    the priors it changes;
  - ABLATION: every rule a checkpoint introduces bites in that checkpoint's own spec and in every
    copy it ships — rendering with the rule switched off (hell.Model(off=...)) must change the
    spec. A test that an app ignoring the rule would still pass is a defect;
  - STALE FILES: acceptance/specs may hold only what this build writes; anything else is listed
    with the command that removes it, and the build stops;
  - DEGREE: see DENSITY above.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

import yaml

from functools import lru_cache
from itertools import combinations
from multiprocessing import Pool

from .oracle import hell, hell_gen
from .oracle.hell import COVERAGE, REQUESTS, RULES, SLUG, TYPE, Model, Refused
from .oracle.hell_scripts import SCRIPTS

MIN_DEGREE, MIN_DEGREE_FROM = 2, 17     # a new rule must cross >= 2 earlier ones from cp17 on

PERSON_PERIOD_SINCE = 47
HEADER_SINCE = 41
top_since = hell.top_since


HARNESS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPECS_DIR = os.path.join(HARNESS_ROOT, "acceptance", "specs")
SHEET_TOKEN = "__SHEET__"


def ts(v) -> str:
    """A TS string literal (double-quoted, JSON escaping is valid TS)."""
    return json.dumps(v, ensure_ascii=False)


def tpl(v: str) -> str:
    """A TS template literal with the sheet token interpolated."""
    body = v.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")
    return "`" + body.replace(SHEET_TOKEN, "${sheet}") + "`"


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.strip().casefold()).strip("_")
    return s or "x"


class HiddenRow(KeyError):
    """A step acts on a retired person's row while that user's screen hides retired people: a
    story must show them first; a generated scenario drops the step (under ablation a refused
    retirement may go through, hiding a row the scenario then reaches for)."""


class Renderer:
    """Runs one script through the model at k and emits the Playwright lines."""

    def __init__(self, n: int, k: int, off=()):
        self.n, self.k = n, k
        self.main = Model(k, sheet=SHEET_TOKEN, off=off)
        self.m = self.main                      # the sheet the current user's page shows
        self.page_sheet: dict[str, str] = {}    # user -> the sheet id their page shows
        self.gone: dict[tuple, str] = {}        # (sheet id, person key) -> var of a row that left
        self.lines: list[str] = []
        self.pages: dict[str, str] = {}
        self.raced: dict[str, list[str]] = {}   # claim var -> the numbers a concurrent open may give it
        self.editor: dict[str, int] = {}        # user -> seq of the claim whose editor they have open
        self.pg = ""
        self.vars: set[str] = set()

    # -- helpers
    _TOKEN_LITERAL = re.compile(r'"((?:[^"\\]|\\.)*__SHEET__(?:[^"\\]|\\.)*)"')

    def emit(self, s: str) -> None:
        # a cell or field whose value is a sheet id (sheet-parent, person-origin, an export line)
        # is rendered through ts() like any other text; the token must still become the test's
        # own `${sheet}`, never the literal placeholder (which no app can show)
        if SHEET_TOKEN in s:
            s = self._TOKEN_LITERAL.sub(lambda m: tpl(json.loads('"' + m.group(1) + '"')), s)
        self.lines.append("    " + s)

    def claim_pos(self, c) -> int:
        """The claim's position under its person counted from the oldest row (what ui.claimAt
        takes): its rank among the person's claims by idx. idx itself is an identity that keeps
        gaps once a claim moved away (reassign, merge, transfer), so it is not a position."""
        p = self.m.people[c.person]
        return sorted(x.idx for x in self.m.person_claims(p)).index(c.idx)

    def var(self, base: str) -> str:
        v, n = base, 2
        while v in self.vars:
            v, n = f"{base}_{n}", n + 1
        self.vars.add(v)
        return v

    def pvar(self, name: str) -> str:
        """The TS variable of a person's row, bound by name on first use; a row the current user
        cannot see is a HiddenRow (a story shows it first; a scenario drops the step)."""
        p = self.m.person(name)
        if not p.var:
            if not self.m.visible(p):
                raise HiddenRow(f"{p.name}'s row is not on {self.m.user}'s screen")
            p.var = self.var("p_" + slugify(p.name))
            self.emit(f"const {p.var} = await ui.personId({self.pg}, {ts(p.name)});")
        return p.var

    def cvar(self, name: str, idx: int) -> str:
        c = self.m.claim(name, idx)
        if not c.var:
            pv = self.pvar(name)
            c.var = self.var(f"c_{slugify(self.m.people[c.person].name)}_{c.idx}")
            self.emit(f"const {c.var} = await ui.claimAt({self.pg}, {pv}, {self.claim_pos(c)});")
        return c.var

    def attempt(self, fn, *a, **kw):
        """Run a model action; True when it went through, False when the screen refused it."""
        try:
            fn(*a, **kw)
            return True
        except Refused:
            return False

    def expect_ok(self, call: str, ok: bool) -> None:
        self.emit(f"expect(await {call}).toBe({'true' if ok else 'false'});")

    @staticmethod
    def sheet_expr(sid: str) -> str:
        """The TS expression for a sheet id: the test's own `sheet`, or a sibling's id built on it."""
        return "sheet" if sid == SHEET_TOKEN else tpl(sid)

    def sid_arg(self, sid: str) -> str:
        return self.sheet_expr(sid)

    def bind_rows(self) -> None:
        """Give a TS variable to every visible row of the current sheet that has none yet (a
        person who arrived by transfer, a clone's rows, claims a plan generated): the test finds
        the person by name and the claim by its place under the person."""
        for p in sorted(self.m.people.values(), key=lambda x: x.order):
            if not self.m.visible(p):
                continue
            if not p.var:
                p.var = self.var("p_" + slugify(p.name))
                self.emit(f"const {p.var} = await ui.personId({self.pg}, {ts(p.name)});")
            for c in self.m.person_claims(p):
                if not c.var:
                    c.var = self.var(f"c_{slugify(p.name)}_{c.idx}")
                    self.emit(f"const {c.var} = await ui.claimAt({self.pg}, {p.var}, {self.claim_pos(c)});")

    # -- steps
    def step(self, st: tuple) -> None:
        op, args = st[0], st[1:]
        for name in hell_gen.row_targets(st):
            p = self.m.people.get(hell.norm_name(name))
            if p is not None and not self.m.visible(p):
                raise HiddenRow(f"step {st!r} acts on {name}'s row while retired people are hidden "
                                f"from {self.m.user}; show them first")
        getattr(self, "s_" + op)(*args)

    def s_as(self, user: str) -> None:
        sid = self.page_sheet.setdefault(user, SHEET_TOKEN)
        self.m = self.main.sibling(sid)
        self.m.user = user
        if user not in self.pages:
            self.pages[user] = f"pg_{user}"
            self.emit(f"const pg_{user} = await ui.userPage(browser, {ts(user)}, sheet);")
        elif user not in self.m.editing:
            # another user may have changed the sheet since this page last loaded it; a page
            # with an editor open keeps it (the stale-edit test needs exactly that)
            self.emit(f"await ui.refresh(pg_{user});")
        self.pg = self.pages[user]

    def s_sheet(self, suffix: str = "") -> None:
        """The current user's page loads another sheet of the family (`""` is the test's own)."""
        sid = SHEET_TOKEN + (f"-{suffix}" if suffix else "")
        self.emit(f"await ui.loadSheet({self.pg}, {self.sheet_expr(sid)});")
        user = self.m.user
        self.page_sheet[user] = sid
        self.m = self.main.sibling(sid)
        self.m.user = user          # sibling() carries the main sheet's user, not this page's
        self.bind_rows()

    def s_today(self, d: str) -> None:
        if self.attempt(self.m.set_today, d):
            self.emit(f"await ui.setToday({self.pg}, {ts(d)});")
        else:
            self.expect_ok(f"ui.setTodayTry({self.pg}, {ts(d)})", False)

    def s_statement(self, name: str, asof: str | None = None) -> None:
        assert self.k >= hell.SINCE["statement"], "statement is only rendered from cp15"
        if asof and self.m.has("statement_asof"):
            ok = self.attempt(self.m.statement, name, asof)
            self.expect_ok(f"ui.statementAsOf({self.pg}, {self.pvar(name)}, {ts(asof)})", ok)
            return
        ok = self.attempt(self.m.statement, name)
        self.expect_ok(f"ui.statement({self.pg}, {self.pvar(name)})", ok)

    def s_unstate(self, name: str) -> None:
        ok = self.attempt(self.m.unstate, name)
        self.expect_ok(f"ui.unstate({self.pg}, {self.pvar(name)})", ok)

    def s_person(self, name: str, grade: str, grade_from: str | None = None, terms=None,
                 extra: dict | None = None) -> None:
        fields = {"name": name, "grade": grade}
        if grade_from and self.m.has("grade_dated"):
            fields["gradeFrom"] = grade_from
        if terms is not None and self.m.has("person_terms"):
            fields["terms"] = str(terms)
        extra = extra or {}
        if "contact" in extra and self.m.has("contact"):
            fields["contact"] = extra["contact"]
        if "tags" in extra and self.m.has("person_tags"):
            fields["tags"] = extra["tags"]
        call = f"ui.addPerson({self.pg}, {ts(fields)})"
        try:
            p = self.m.add_person(name, grade, grade_from, terms=terms, contact=extra.get("contact"),
                                  tags=extra.get("tags"))
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        p.var = self.var("p_" + slugify(name))
        self.emit(f"const {p.var} = ui.must(await {call});")

    def s_edit_open(self, name: str) -> None:
        self.m.edit_open(name)
        self.emit(f"await ui.editOpen({self.pg}, {self.pvar(name)});")

    def _fields(self, fields: dict) -> dict:
        out = {}
        for key, val in fields.items():
            if key == "grade_from":
                if self.m.has("grade_dated"):
                    out["gradeFrom"] = val
            elif key == "terms":
                if self.m.has("person_terms"):
                    out["terms"] = str(val)
            elif key == "contact":
                if self.m.has("contact"):
                    out["contact"] = val
            elif key == "tags":
                if self.m.has("person_tags"):
                    out["tags"] = val
            elif key == "terms_from":
                if self.m.has("person_terms_dated"):
                    out["termsFrom"] = val
            else:
                out[key] = val
        return out

    def _save(self, fields: dict) -> tuple[bool, str]:
        """Save the open editor in the model: went through?, and the extra helper argument naming the
        grade the row then shows when that is not the grade entered (a grade dated from another day)."""
        try:
            p = self.m.edit_save(fields)
        except Refused:
            self.m.editing.pop(self.m.user, None)
            return False, ""
        out = {}
        if fields.get("grade") is not None and self.m.grade_now(p) != fields["grade"]:
            out["grade"] = self.m.grade_now(p)
        if "terms" in fields and self.m.has("person_terms"):
            now = self.m.person_terms_now(p)
            now_text = "" if now is None else str(now)
            if now_text != str(fields["terms"]):
                out["terms"] = now_text
        shows = f", {ts(out)}" if out else ""
        return True, shows

    def s_edit_save(self, fields: dict) -> None:
        ok, shows = self._save(fields)
        self.expect_ok(f"ui.editSave({self.pg}, {ts(self._fields(fields))}{shows})", ok)

    def s_edit(self, name: str, fields: dict) -> None:
        pv = self.pvar(name)
        self.m.edit_open(name)
        ok, shows = self._save(fields)
        self.expect_ok(f"ui.editPerson({self.pg}, {pv}, {ts(self._fields(fields))}{shows})", ok)

    def s_bulk_grade(self, names: list, grade: str, start: str | None = None) -> None:
        pvs = [self.pvar(n) for n in names]
        done = self.m.bulk_grade(names, grade, start)
        f = {"grade": grade}
        if start:
            f["from"] = start
        self.emit(f"expect(await ui.bulkGrade({self.pg}, [{', '.join(pvs)}], {ts(f)})).toBe({done});")

    def number_of(self, ref):
        """A claim number in a script: literal, or ("number", person, idx) for the number that
        claim has now (so a later change of numbering leaves the story valid)."""
        if isinstance(ref, tuple):
            return self.m.claim(ref[1], ref[2]).number or ""
        return ref

    def _claim_fields(self, amount, when, note, corrects, extra=None) -> dict:
        f = {"amount": amount}
        if when:
            f["date"] = when
        if note:
            f["note"] = note
        if corrects and self.m.has("correction"):
            f["corrects"] = self.number_of(corrects)
        extra = extra or {}
        if "ref" in extra and self.m.has("ref"):
            f["ref"] = extra["ref"]
        if "tags" in extra and self.m.has("tags"):
            f["tags"] = extra["tags"]
        return f

    def s_claim(self, name, amount, when=None, note="", corrects=None, extra=None) -> None:
        pv = self.pvar(name)
        corrects = self.number_of(corrects) if corrects else corrects
        call = f"ui.addClaim({self.pg}, {pv}, {ts(self._claim_fields(amount, when, note, corrects, extra))})"
        try:
            c = self.m.add_claim(name, amount, when, note, corrects, extra=extra)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        c.var = self.var(f"c_{slugify(name)}_{c.idx}")
        self.emit(f"const {c.var} = ui.must(await {call});")

    def s_claim2(self, name, amount, when, note) -> None:
        assert self.k >= 14, "claim2 is only rendered from cp14"
        pv = self.pvar(name)
        call = f"ui.addClaimTwice({self.pg}, {pv}, {ts(self._claim_fields(amount, when, note, None))})"
        try:
            c = self.m.add_claim(name, amount, when, note, twice=True)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        c.var = self.var(f"c_{slugify(name)}_{c.idx}")
        n = len(self.m.person_claims(self.m.person(name)))
        self.emit(f"const {c.var} = ui.must(await {call});")
        self.emit(f"expect(await ui.claimCount({self.pg}, {pv})).toBe({n});")

    def s_paste(self, lines: list) -> None:
        text = "\n".join(lines)
        call = f"ui.pasteClaims({self.pg}, {ts(text)})"
        try:
            made = self.m.paste_claims(lines)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({made});")
        for c in self.m.claims:
            if not c.var:
                c.var = self.var(f"c_{slugify(self.m.people[c.person].name)}_{c.idx}")
                self.emit(f"const {c.var} = await ui.claimAt({self.pg}, {self.m.people[c.person].var}, {self.claim_pos(c)});")

    def _edit_fields(self, fields: dict) -> dict:
        return {k: v for k, v in fields.items()
                if not (k == "ref" and not self.m.has("ref")) and not (k == "tags" and not self.m.has("tags"))}

    def s_claim_edit(self, name, idx, fields) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.edit_claim, name, idx, fields)
        self.expect_ok(f"ui.editClaim({self.pg}, {cv}, {ts(self._edit_fields(fields))})", ok)

    def s_inline(self, name, idx, amount) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.edit_inline, name, idx, amount)
        self.expect_ok(f"ui.editInline({self.pg}, {cv}, {ts(amount)})", ok)

    def s_remind(self, name, idx) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.remind, name, idx)
        self.expect_ok(f"ui.remind({self.pg}, {cv})", ok)

    def s_comment(self, name, idx, text) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.add_comment, name, idx, text)
        self.expect_ok(f"ui.addComment({self.pg}, {cv}, {ts(text)})", ok)

    def s_holiday(self, d) -> None:
        ok = self.attempt(self.m.add_holiday, d)
        self.expect_ok(f"ui.addHoliday({self.pg}, {ts(d)})", ok)

    def s_void_reason(self, reason) -> None:
        ok = self.attempt(self.m.add_void_reason, reason)
        self.expect_ok(f"ui.addVoidReason({self.pg}, {ts(reason)})", ok)

    def s_bulk_reassign(self, items, to) -> None:
        cvs = [self.cvar(n, i) for n, i in items]
        res = self.m.bulk_reassign(items, to)
        done = sum(1 for r in res if r)
        self.emit(f"expect(await ui.bulkReassign({self.pg}, [{', '.join(cvs)}], {ts(self.m.person(to).name)})).toEqual("
                  f"{{ reassigned: {done}, refused: {len(res) - done} }});")

    def s_rate_preview(self, grade, pct) -> None:
        res = self.m.rate_preview(grade, pct)
        call = f"ui.ratePreview({self.pg}, {ts(grade)}, {ts(pct)})"
        if res is None:
            self.emit(f"expect(await {call}).toBeNull();")
        else:
            self.emit(f"expect(await {call}).toEqual({{ count: {res[0]}, diff: {ts(res[1])} }});")

    def s_claim_edit_open(self, name, idx) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.claim_edit_open, name, idx)
        if ok:
            self.editor[self.m.user] = self.m.claim(name, idx).seq
        self.expect_ok(f"ui.claimEditOpen({self.pg}, {cv})", ok)

    def _editor_open(self, name, idx) -> bool:
        """Whether the current user has this claim's editor open. A script fixed at an early
        checkpoint may save or cancel an editor that a later rule refused to open (a pasted claim
        arrives OPEN from cp152): there is then no editor on the screen to act on, and the step is
        dropped, as a step on a hidden row is."""
        return self.editor.get(self.m.user) == self.m.claim(name, idx).seq

    def s_claim_edit_save(self, name, idx, fields) -> None:
        if not self._editor_open(name, idx):
            return
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.edit_claim, name, idx, fields)
        if ok:
            self.m.locks.pop(self.m.claim(name, idx).seq, None)
            self.editor.pop(self.m.user, None)   # a refused save leaves the editor open
        self.expect_ok(f"ui.claimEditSave({self.pg}, {cv}, {ts(fields)})", ok)

    def s_claim_edit_cancel(self, name, idx) -> None:
        if not self._editor_open(name, idx):
            return
        cv = self.cvar(name, idx)
        self.m.claim_edit_cancel(name, idx)
        self.editor.pop(self.m.user, None)
        self.emit(f"await ui.claimEditCancel({self.pg}, {cv});")

    def _action(self, name, idx, action, fn, *extra) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(fn, name, idx, *extra)
        tail = "".join(f", {ts(x)}" for x in extra)
        self.expect_ok(f"ui.claimAction({self.pg}, {cv}, {ts(action)}{tail})", ok)

    def s_open(self, name, idx):
        self._action(name, idx, "open", self.m.open_claim)

    def s_delete(self, name, idx):
        self._action(name, idx, "delete", self.m.delete_claim)

    def s_restore(self, name, idx):
        self._action(name, idx, "restore", self.m.restore_claim)

    # ---- Act III steps
    def s_audit_view(self, filt: str = "") -> None:
        lines = self.m.audit_view(filt, upto=self.n)
        body = ",\n      ".join(tpl(line) for line in lines)
        self.emit(f"await ui.expectAuditView({self.pg}, {ts(filt)}, [\n      {body}\n    ]);")

    # ---- Act V steps
    def s_snapshot_compare(self, start, end=None) -> None:
        lines = [x.strip() for x in self.m.snapshot_compare(start, end)]
        self.emit(f"expect(await ui.snapshotCompare({self.pg}, {ts(start)}, {ts(end or '')})).toEqual({ts(lines)});")

    def _plan_var(self, name, idx) -> str:
        return self.m.plan_of(name, idx).var

    def s_plan_pause(self, name, idx, on) -> None:
        pv = self._plan_var(name, idx)
        ok = self.attempt(self.m.pause_plan, name, idx, on)
        self.expect_ok(f"ui.planPause({self.pg}, {pv}, {'true' if on else 'false'})", ok)

    def s_plan_amount(self, name, idx, amount) -> None:
        pv = self._plan_var(name, idx)
        ok = self.attempt(self.m.change_plan_amount, name, idx, amount)
        self.expect_ok(f"ui.planAmount({self.pg}, {pv}, {ts(amount)})", ok)

    def s_rollover(self, year) -> None:
        call = f"ui.rollover({self.pg}, {ts(year)})"
        try:
            n = self.m.rollover(year)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")

    def s_rollover_undo(self) -> None:
        ok = self.attempt(self.m.rollover_undo)
        self.expect_ok(f"ui.rolloverUndo({self.pg})", ok)

    def s_compare(self, suffix) -> None:
        sid = SHEET_TOKEN + (f"-{suffix}" if suffix else "")
        lines = [x.strip() for x in self.m.compare_sheet(sid)]
        self.emit(f"expect(await ui.compareSheet({self.pg}, {self.sheet_expr(sid)})).toEqual({ts(lines)});")

    def s_share(self, name, idx, who, share) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.share_claim, name, idx, who, share)
        who_name = self.m.find_person(who).name if self.m.find_person(who) else who
        self.expect_ok(f"ui.shareClaim({self.pg}, {cv}, {ts(who_name)}, {ts(share)})", ok)

    def s_assign_review(self, name, idx, user) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.assign_review, name, idx, user)
        self.expect_ok(f"ui.assignReview({self.pg}, {cv}, {ts(user)})", ok)

    def s_grade_retire(self, g) -> None:
        ok = self.attempt(self.m.retire_grade, g)
        self.expect_ok(f"ui.retireGrade({self.pg}, {ts(g)})", ok)

    def s_grade_add(self, g) -> None:
        ok = self.attempt(self.m.add_grade, g)
        self.expect_ok(f"ui.addGrade({self.pg}, {ts(g)})", ok)

    def s_grade_merge(self, src, into) -> None:
        ok = self.attempt(self.m.merge_grade, src, into)
        self.expect_ok(f"ui.mergeGrade({self.pg}, {ts(src)}, {ts(into)})", ok)

    def s_preview(self, d) -> None:
        self.m.set_preview(d)
        self.emit(f"await ui.setPreview({self.pg}, {ts(d)});")

    def s_preview_clear(self) -> None:
        self.m.set_preview(None)
        self.emit(f"await ui.clearPreview({self.pg});")

    def s_set_due_by(self, name, idx, new) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.set_due_by, name, idx, new)
        self.expect_ok(f"ui.setDueBy({self.pg}, {cv}, {ts(new)})", ok)

    def s_bulk_hold(self, names, start=None, end=None) -> None:
        pvs = [self.pvar(n) for n in names]
        done = self.m.bulk_hold(names, start, end)
        f = {}
        if start:
            f["from"] = start
        if end:
            f["to"] = end
        self.emit(f"expect(await ui.bulkHold({self.pg}, [{', '.join(pvs)}], {ts(f)})).toBe({done});")

    def s_merge_undo(self, name) -> None:
        ok = self.attempt(self.m.merge_undo, name)
        self.expect_ok(f"ui.mergeUndo({self.pg}, {self.pvar(name)})", ok)
        if ok:
            self.bind_rows()

    def s_withdraw_rate(self, grade, start=None) -> None:
        ok = self.attempt(self.m.withdraw_rate, grade, start)
        self.expect_ok(f"ui.withdrawRate({self.pg}, {ts(grade)}, {ts(start or 'start')})", ok)

    def s_policy(self) -> None:
        self.emit(f"expect(await ui.policyLines({self.pg})).toEqual({ts(self.m.policy_lines())});")

    def s_export_periods(self) -> None:
        self.emit(f"expect(await ui.exportPeriods({self.pg})).toBe({ts(self.m.export_periods_csv())});")

    def s_export_tree(self) -> None:
        self.emit(f"expect(await ui.exportTree({self.pg})).toBe({ts(self.m.export_tree_csv())});")

    def s_export_person(self, name) -> None:
        p = self.m.person(name)
        self.emit(f"expect(await ui.exportPerson({self.pg}, {p.var})).toBe({ts(self.m.export_person_csv(p))});")

    def s_export_policy(self) -> None:
        self.emit(f"expect(await ui.exportPolicy({self.pg})).toBe({ts(self.m.export_policy_csv())});")

    def s_timeline(self, name, idx) -> None:
        c = self.m.claim(name, idx)
        lines = self.m.claim_timeline(c, upto=self.n)
        body = ",\n      ".join(tpl(line) for line in lines)
        self.emit(f"await ui.expectClaimTimeline({self.pg}, {c.var}, [\n      {body}\n    ]);")

    def s_alias(self, name, alias) -> None:
        ok = self.attempt(self.m.add_alias, name, alias)
        self.expect_ok(f"ui.addAlias({self.pg}, {self.pvar(name)}, {ts(alias)})", ok)

    def s_template(self, name, amount, note) -> None:
        ok = self.attempt(self.m.save_template, name, amount, note)
        self.expect_ok(f"ui.saveTemplate({self.pg}, {ts({'name': name, 'amount': amount, 'note': note})})", ok)

    def s_claim_template(self, name, template) -> None:
        pv = self.pvar(name)
        call = f"ui.claimFromTemplate({self.pg}, {pv}, {ts(template)})"
        try:
            c = self.m.claim_from_template(name, template)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        c.var = self.var(f"c_{slugify(name)}_{c.idx}")
        self.emit(f"const {c.var} = ui.must(await {call});")

    def s_pool(self, name) -> None:
        ok = self.attempt(self.m.add_pool, name)
        self.expect_ok(f"ui.addPool({self.pg}, {ts(name)})", ok)

    def s_pool_member(self, pool, who, share, start=None, end=None) -> None:
        ok = self.attempt(self.m.add_pool_member, pool, who, share, start, end)
        f = {"member": who if who.startswith("pool:") else self.m.find_person(who).name if self.m.find_person(who) else who,
             "share": share}
        if self.m.k >= RULES["pool_dated"]:
            if start:
                f["from"] = start
            if end:
                f["to"] = end
        self.expect_ok(f"ui.addPoolMember({self.pg}, {ts(pool)}, {ts(f)})", ok)

    def s_merge(self, b, a) -> None:
        pb = self.m.find_person(b)
        bkey, bvar = (self.m._key(pb), pb.var) if pb is not None else (hell.norm_name(b), "")
        ok = self.attempt(self.m.merge, b, a)
        self.expect_ok(f"ui.merge({self.pg}, {bvar or self.pvar(b)}, {ts(self.m.person(a).name)})", ok)
        if ok:
            self.gone[(self.m.sheet, bkey)] = bvar
            self.bind_rows()

    def s_transfer(self, name, suffix) -> None:
        sid = SHEET_TOKEN + (f"-{suffix}" if suffix else "")
        p = self.m.person(name)
        key, var = self.m._key(p), p.var
        ok = self.attempt(self.m.transfer, name, sid)
        self.expect_ok(f"ui.transfer({self.pg}, {var}, {self.sheet_expr(sid)})", ok)
        if ok:
            self.gone[(self.m.sheet, key)] = var

    def s_clone(self, suffix) -> None:
        sid = SHEET_TOKEN + f"-{suffix}"
        ok = self.attempt(self.m.clone_sheet, sid)
        self.expect_ok(f"ui.cloneSheet({self.pg}, {self.sheet_expr(sid)})", ok)

    def s_import_people(self, lines) -> None:
        text = "\n".join(lines)
        call = f"ui.importPeople({self.pg}, {ts(text)})"
        try:
            added, updated = self.m.import_people(lines)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        exp = {"added": added}
        if self.m.on("import_upsert"):
            exp["updated"] = updated
        self.emit(f"expect(await {call}).toMatchObject({ts(exp)});")
        self.bind_rows()

    def s_import_rates(self, lines) -> None:
        text = "\n".join(lines)
        call = f"ui.importRates({self.pg}, {ts(text)})"
        try:
            n = self.m.import_rates(lines)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")

    def s_move(self, name, direction) -> None:
        ok = self.attempt(self.m.move_person, name, direction)
        self.expect_ok(f"ui.movePerson({self.pg}, {self.pvar(name)}, {ts(direction)})", ok)

    def s_order(self) -> None:
        vs = [p.var for p in self.m.displayed() if p.var and self.m.visible(p)]
        self.emit(f"expect(await ui.personOrder({self.pg})).toEqual([{', '.join(vs)}]);")

    def s_sort(self, key) -> None:
        self.m.set_sort(key)
        self.emit(f"await ui.sortBy({self.pg}, {ts(key)});")

    def s_bulk_retire(self, names, when) -> None:
        pvs = [self.pvar(n) for n in names]
        done = self.m.bulk_retire(names, when)
        self.emit(f"expect(await ui.bulkRetire({self.pg}, [{', '.join(pvs)}], {ts(when)})).toBe({done});")

    def s_unretire(self, name) -> None:
        ok = self.attempt(self.m.unretire, name)
        self.expect_ok(f"ui.unretire({self.pg}, {self.pvar(name)})", ok)

    def s_plan(self, name, amount, start, every, end, sheet_suffix=None) -> None:
        pv = self.pvar(name)
        f = {"amount": amount, "start": start, "end": end}
        sid = None
        if sheet_suffix is not None and self.m.k >= RULES["plan_tree"]:
            sid = SHEET_TOKEN + (f"-{sheet_suffix}" if sheet_suffix else "")
            f["sheet"] = sid
        if str(every).startswith("m") and self.m.k >= RULES["monthly_plans"]:
            f["day"] = every[1:]
        else:
            f["every"] = str(every)
        call = f"ui.addPlan({self.pg}, {pv}, {ts(f)})"
        if sid:
            call = call.replace(ts(sid), tpl(sid))
        try:
            pl = self.m.add_plan(name, amount, start, every, end, sid)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        pl.var = self.var(f"pl_{slugify(name)}_{pl.pid}")
        self.emit(f"const {pl.var} = ui.must(await {call});")

    def s_generate(self) -> None:
        call = f"ui.generatePlans({self.pg})"
        try:
            n = self.m.generate_plans()
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")
        self.bind_rows()

    def s_line(self, name, idx, label, qty, unit) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.add_line, name, idx, label, qty, unit)
        self.expect_ok(f"ui.addLine({self.pg}, {cv}, {ts({'label': label, 'qty': qty, 'unit': unit})})", ok)

    def s_inline_grade(self, name, grade) -> None:
        ok = self.attempt(self.m.inline_grade, name, grade)
        self.expect_ok(f"ui.inlineGrade({self.pg}, {self.pvar(name)}, {ts(grade)})", ok)

    def s_bulk_redate(self, items, new) -> None:
        cvs = [self.cvar(n, i) for n, i in items]
        res = self.m.bulk_redate(items, new)
        done = sum(1 for r in res if r)
        self.emit(f"expect(await ui.bulkRedate({self.pg}, [{', '.join(cvs)}], {ts(new)})).toEqual("
                  f"{{ redated: {done}, refused: {len(res) - done} }});")

    def s_generate_fy(self, year) -> None:
        call = f"ui.generateFy({self.pg}, {ts(year)})"
        try:
            n = self.m.generate_fy(year)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")

    def s_search(self, text) -> None:
        lines = [x.strip() for x in self.m.search(text)]
        body = ", ".join(tpl(x) for x in lines)
        self.emit(f"expect(await ui.search({self.pg}, {ts(text)})).toEqual([{body}]);")

    def s_export_claims(self) -> None:
        self.emit(f"expect(await ui.exportClaims({self.pg})).toBe({ts(self.m.export_claims_csv())});")

    def s_export_pools(self) -> None:
        self.emit(f"expect(await ui.exportPools({self.pg})).toBe({ts(self.m.export_pools_csv())});")

    def s_settle(self, name, idx, *on):
        on = on if (on and self.m.has("settle_date")) else ()
        self._action(name, idx, "settle", self.m.settle_claim, *on)

    def s_review(self, name, idx):
        self._action(name, idx, "review", self.m.review_claim)

    def s_waive(self, name, idx) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.waive, name, idx)
        self.expect_ok(f"ui.waive({self.pg}, {cv})", ok)

    def s_claim_hold(self, name, idx) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.hold_claim, name, idx)
        self.expect_ok(f"ui.holdClaim({self.pg}, {cv})", ok)

    def s_settle_part(self, name, idx, amount) -> None:
        cv = self.cvar(name, idx)
        pv = self.pvar(name)
        call = f"ui.settlePart({self.pg}, {pv}, {cv}, {ts(amount)})"
        try:
            c = self.m.settle_part(name, idx, amount)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        c.var = self.var(f"c_{slugify(name)}_{c.idx}")
        self.emit(f"const {c.var} = ui.must(await {call});")

    def s_flag(self, name, reason, until) -> None:
        ok = self.attempt(self.m.flag, name, reason, until)
        shows = ""
        if ok:
            p = self.m.person(name)
            shows = f", {ts(p.flag[0] if self.m.flag_in_force(p) else '')}"
        self.expect_ok(f"ui.flag({self.pg}, {self.pvar(name)}, {ts(reason)}, {ts(until)}{shows})", ok)

    def s_approver(self, name, user) -> None:
        ok = self.attempt(self.m.set_approver, name, user)
        self.expect_ok(f"ui.setApprover({self.pg}, {self.pvar(name)}, {ts(user)})", ok)

    def s_note(self, text) -> None:
        ok = self.attempt(self.m.add_note, text)
        self.expect_ok(f"ui.addNote({self.pg}, {ts(text)})", ok)

    def s_crew(self, name, lead) -> None:
        ok = self.attempt(self.m.add_crew, name, lead)
        lead_name = self.m.find_person(lead).name if self.m.find_person(lead) else lead
        self.expect_ok(f"ui.addCrew({self.pg}, {ts(name)}, {ts(lead_name)})", ok)

    def s_crew_member(self, crew, who) -> None:
        ok = self.attempt(self.m.add_crew_member, crew, who)
        who_name = self.m.find_person(who).name if self.m.find_person(who) else who
        self.expect_ok(f"ui.addCrewMember({self.pg}, {ts(crew)}, {ts(who_name)})", ok)

    def s_lock(self, name, on) -> None:
        ok = self.attempt(self.m.lock_period, name, on)
        self.expect_ok(f"ui.periodAction({self.pg}, {ts(name)}, {ts('lock' if on else 'unlock')})", ok)

    def s_generate_quarters(self, year) -> None:
        call = f"ui.generateQuarters({self.pg}, {ts(year)})"
        try:
            n = self.m.generate_quarters(year)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")

    def s_import_openings(self, lines) -> None:
        text = "\n".join(lines)
        call = f"ui.importOpenings({self.pg}, {ts(text)})"
        try:
            n = self.m.import_openings(lines)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({n});")

    def s_transfer_undo(self, name) -> None:
        p = self.m.person(name)
        key, var = self.m._key(p), p.var
        ok = self.attempt(self.m.transfer_undo, name)
        self.expect_ok(f"ui.transferUndo({self.pg}, {var})", ok)
        if ok:
            self.gone[(self.m.sheet, key)] = var

    def s_bulk_void(self, items, *reason) -> None:
        cvs = [self.cvar(n, i) for n, i in items]
        reason = reason if (reason and self.m.has("void_reasons")) else ()
        res = self.m.bulk_void(items, *reason)
        done = sum(1 for r in res if r)
        tail = f", {ts(reason[0])}" if reason else ""
        self.emit(f"expect(await ui.bulkVoid({self.pg}, [{', '.join(cvs)}]{tail})).toEqual("
                  f"{{ voided: {done}, refused: {len(res) - done} }});")

    def s_locale(self, locale) -> None:
        self.m.set_locale(locale)
        self.emit(f"await ui.setLocale({self.pg}, {ts(locale)});")

    def s_columns(self, hidden) -> None:
        self.m.set_columns(hidden)
        self.emit(f"await ui.setColumns({self.pg}, {ts(list(hidden))});")

    def s_activity(self) -> None:
        self.emit(f"expect(await ui.activity({self.pg})).toEqual({ts([x.strip() for x in self.m.activity()])});")

    def s_dups(self) -> None:
        self.emit(f"expect(await ui.dups({self.pg})).toEqual({ts([x.strip() for x in self.m.dups()])});")

    def s_export_statement(self, name) -> None:
        p = self.m.person(name)
        self.emit(f"expect(await ui.exportStatement({self.pg}, {p.var})).toBe({ts(self.m.export_statement_csv(p))});")

    def s_void(self, name, idx, *reason):
        reason = reason if (reason and self.m.has("void_reasons")) else ()
        self._action(name, idx, "void", self.m.void_claim, *reason)

    def s_approve(self, name, idx):
        self._action(name, idx, "approve", self.m.approve_claim)

    def s_reject(self, name, idx, reason):
        self._action(name, idx, "reject", self.m.reject_claim, reason)

    def s_resettle(self, name, idx):
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.resettle_claim, name, idx)
        self.expect_ok(f"ui.resettle({self.pg}, {cv})", ok)

    def s_defer(self, name, idx, until):
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.defer_claim, name, idx, until)
        self.expect_ok(f"ui.defer({self.pg}, {cv}, {ts(until)})", ok)

    def s_proof(self, name, idx, *kind):
        cv = self.cvar(name, idx)
        kind = kind if (kind and self.m.has("proof_kinds")) else ()
        ok = self.attempt(self.m.add_proof, name, idx, *kind)
        tail = f", {ts(kind[0])}" if kind else ""
        self.expect_ok(f"ui.addProof({self.pg}, {cv}{tail})", ok)

    def s_redate(self, name, idx, new):
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.redate_claim, name, idx, new)
        self.expect_ok(f"ui.redate({self.pg}, {cv}, {ts(new)})", ok)

    def s_split(self, name, idx, amount):
        cv = self.cvar(name, idx)
        pv = self.pvar(name)
        call = f"ui.split({self.pg}, {pv}, {cv}, {ts(amount)})"
        try:
            c = self.m.split_claim(name, idx, amount)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        c.var = self.var(f"c_{slugify(name)}_{c.idx}")
        self.emit(f"const {c.var} = ui.must(await {call});")

    def s_open_both(self, a, b) -> None:
        (n1, i1, u1), (n2, i2, u2) = a, b
        for u in (u1, u2):
            if u not in self.pages:
                self.s_as(u)
        c1, c2 = self.cvar(n1, i1), self.cvar(n2, i2)
        self.emit(f"await Promise.all([ui.claimAction({self.pages[u1]}, {c1}, \"open\"), "
                  f"ui.claimAction({self.pages[u2]}, {c2}, \"open\")]);")
        saved = self.m.user
        self.m.user = u1
        self.m.open_claim(n1, i1)
        self.m.user = u2
        self.m.open_claim(n2, i2)
        self.m.user = saved
        nums = sorted([self.m.claim(n1, i1).number or "", self.m.claim(n2, i2).number or ""])
        self.emit(f"expect((await ui.numbersOf({self.pg}, [{c1}, {c2}])).sort()).toEqual({ts(nums)});")
        # Which of the two numbers each claim got is the server's race to decide: the set above is
        # the assertion, and each claim's own number cell accepts either.
        self.raced[c1] = self.raced[c2] = nums

    def s_rate(self, grade, pct, start=None, end=None) -> None:
        f = {"grade": grade, "pct": pct}
        if start and self.m.has("rate_dated"):
            f["from"] = start
        if end and self.m.has("rate_ended"):
            f["to"] = end
        ok = self.attempt(self.m.set_rate, grade, pct, start, end)
        self.expect_ok(f"ui.setRate({self.pg}, {ts(f)})", ok)

    def s_period(self, name, start, end, cap=None) -> None:
        ok = self.attempt(self.m.add_period, name, start, end, cap)
        f = {'name': name, 'from': start, 'to': end}
        if cap is not None and self.m.has("period_cap"):
            f["cap"] = cap
        self.expect_ok(f"ui.addPeriod({self.pg}, {ts(f)})", ok)

    def s_generate_periods(self, start, end) -> None:
        call = f"ui.generatePeriods({self.pg}, {ts(start)}, {ts(end)})"
        try:
            made = self.m.generate_periods(start, end)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        self.emit(f"expect(await {call}).toBe({made});")

    def s_close(self, name) -> None:
        ok = self.attempt(self.m.close_period, name)
        self.expect_ok(f"ui.periodAction({self.pg}, {ts(name)}, \"close\")", ok)

    def s_soft_close(self, name) -> None:
        ok = self.attempt(self.m.soft_close_period, name)
        self.expect_ok(f"ui.periodAction({self.pg}, {ts(name)}, \"soft-close\")", ok)

    def s_reopen(self, name) -> None:
        ok = self.attempt(self.m.reopen_period, name)
        self.expect_ok(f"ui.periodAction({self.pg}, {ts(name)}, \"reopen\")", ok)

    def s_quick(self, name, amount) -> None:
        existing = self.m.find_person(name)
        if existing is not None and not self.m.visible(existing):
            raise HiddenRow(f"quick add names {existing.name}, whose row {self.m.user} cannot see")
        call = f"ui.quickAdd({self.pg}, {ts({'name': name, 'amount': amount})})"
        try:
            c = self.m.quick_add(name, amount)
        except Refused:
            self.emit(f"expect(await {call}).toBeNull();")
            return
        p = self.m.person(name)
        if existing is not None:
            # the typed name may be an alias (cp102): the helper finds the new claim under the row
            # the model resolved it to, not under a row showing the typed text
            call = f"ui.quickAdd({self.pg}, {ts({'name': name, 'amount': amount})}, {self.pvar(name)})"
        c.var = self.var(f"c_{slugify(p.name)}_{c.idx}")
        self.emit(f"const {c.var} = ui.must(await {call});")
        if not p.var:
            p.var = self.var("p_" + slugify(name))
            self.emit(f"const {p.var} = await ui.personId({self.pg}, {ts(p.name)});")

    def s_retire(self, name, when) -> None:
        ok = self.attempt(self.m.retire, name, when)
        self.expect_ok(f"ui.retire({self.pg}, {self.pvar(name)}, {ts(when)})", ok)

    def s_hold(self, name, start=None, end=None) -> None:
        ok = self.attempt(self.m.hold, name, start, end)
        f = {}
        if self.m.has("hold_interval"):
            if start:
                f["from"] = start
            if end:
                f["to"] = end
        self.expect_ok(f"ui.hold({self.pg}, {self.pvar(name)}, {ts(f)})", ok)

    def s_watch(self, name, on: bool) -> None:
        p = self.m.person(name)
        on = self.m.user not in p.watchers          # a toggle: the click flips the state
        ok = self.attempt(self.m.watch, name, on)
        self.expect_ok(f"ui.watch({self.pg}, {self.pvar(name)}, {'true' if on else 'false'})", ok)

    def s_show_retired(self, on: bool) -> None:
        self.m.set_show_retired(on)
        self.emit(f"await ui.showRetired({self.pg}, {'true' if on else 'false'});")

    def s_role(self, user, role) -> None:
        ok = self.attempt(self.m.set_role, user, role)
        self.expect_ok(f"ui.setRole({self.pg}, {ts(user)}, {ts(role)})", ok)

    def s_delegate(self, user, start, end) -> None:
        ok = self.attempt(self.m.delegate, user, start, end)
        self.expect_ok(f"ui.delegate({self.pg}, {ts({'user': user, 'from': start, 'to': end})})", ok)

    def s_archive(self) -> None:
        ok = self.attempt(self.m.archive_sheet)
        self.expect_ok(f"ui.archive({self.pg})", ok)

    def s_asof(self, d: str) -> None:
        self.m.set_asof(d)
        self.emit(f"await ui.setAsOf({self.pg}, {ts(d)});")

    def s_asof_clear(self) -> None:
        self.m.set_asof(None)
        self.emit(f"await ui.clearAsOf({self.pg});")

    def s_setting(self, key, value, start=None) -> None:
        if SHEET_TOKEN in value:
            if self.attempt(self.m.set_setting, key, value):
                self.emit(f"await ui.setSetting({self.pg}, {ts(key)}, {tpl(value)});")
            else:
                self.expect_ok(f"ui.setSettingTry({self.pg}, {ts(key)}, {tpl(value)})", False)
            return
        if start and self.m.has("settings_dated"):
            ok = self.attempt(self.m.set_setting, key, value, start)
            shows = self.m.setting(key) or hell.STARTING_VALUES.get(key, "")
            self.expect_ok(f"ui.setSettingDated({self.pg}, {ts(key)}, {ts(value)}, {ts(start)}, {ts(shows)})", ok)
            return
        if self.attempt(self.m.set_setting, key, value):
            self.emit(f"await ui.setSetting({self.pg}, {ts(key)}, {ts(value)});")
        else:
            self.expect_ok(f"ui.setSettingTry({self.pg}, {ts(key)}, {ts(value)})", False)

    def s_patron(self, name, patron) -> None:
        ok = self.attempt(self.m.add_patron, name, patron)
        self.expect_ok(f"ui.addPatron({self.pg}, {self.pvar(name)}, {ts(self.m.person(patron).name)})", ok)

    def s_reassign(self, name, idx, to) -> None:
        cv = self.cvar(name, idx)
        ok = self.attempt(self.m.reassign_claim, name, idx, to)
        self.expect_ok(f"ui.reassign({self.pg}, {cv}, {ts(self.m.person(to).name)})", ok)

    def s_bulk_open(self, items) -> None:
        cvs = [self.cvar(n, i) for n, i in items]
        res = self.m.bulk_open(items)
        opened = sum(1 for r in res if r)
        self.emit(f"expect(await ui.bulkOpen({self.pg}, [{', '.join(cvs)}])).toEqual("
                  f"{{ opened: {opened}, refused: {len(res) - opened} }});")

    def s_bulk_settle(self, items) -> None:
        cvs = [self.cvar(n, i) for n, i in items]
        res = self.m.bulk_settle(items)
        done = sum(1 for r in res if r)
        self.emit(f"expect(await ui.bulkSettle({self.pg}, [{', '.join(cvs)}])).toEqual("
                  f"{{ settled: {done}, refused: {len(res) - done} }});")

    def s_export(self) -> None:
        self.emit(f"expect(await ui.exportCsv({self.pg})).toBe({ts(self.m.export_csv())});")

    def s_hidden(self, name) -> None:
        p = self.m.people.get(hell.norm_name(name))
        pv = p.var if p is not None else self.gone[(self.m.sheet, hell.norm_name(name))]
        self.emit(f"await expect({self.pg}.getByTestId(\"person-row-\" + {pv})).toHaveCount(0);")

    def s_check(self, spec: dict) -> None:
        pg = self.pg
        v = self.m.view()
        if not (self.lines and self.lines[-1].strip() == f"await ui.refresh({pg});"):
            self.emit(f"await ui.refresh({pg});")
        if spec.get("header"):
            self.emit(f"await expect({pg}.getByTestId(\"current-user\")).toHaveText({ts(v['user'])});")
            self.emit(f"await expect({pg}.getByTestId(\"sheet-current-id\")).toHaveText({self.sheet_expr(self.m.sheet)});")
        if spec.get("today") and self.n >= 2:
            self.emit(f"await expect({pg}.getByTestId(\"sheet-today\")).toHaveText({ts(v['today'])});")
        if spec.get("sheet"):
            for tid, val in v["sheet_cells"].items():
                if top_since(tid) <= self.n:
                    self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        for key, row in v["people"].items():
            pv = row["var"]
            if not pv:
                continue
            rv = f"{pg}.getByTestId(\"person-row-\" + {pv})"
            if not row["visible"]:
                if spec.get("people") or spec.get("claims"):
                    self.emit(f"await expect({rv}).toHaveCount(0);")
                continue
            for cell in spec.get("people") or []:
                tid = f"person-{cell}"
                if cell in v["hidden"]:
                    self.emit(f"await expect({rv}.getByTestId({ts(tid)})).toHaveCount(0);")
                    continue
                if tid in row["cells"]:
                    val = row["cells"][tid]
                    if isinstance(val, list):
                        self.emit(f"await expect({rv}.getByTestId({ts(tid + '-line')})).toHaveText({ts(val)});")
                    else:
                        self.emit(f"await expect({rv}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
            if spec.get("person_periods") and self.n >= PERSON_PERIOD_SINCE:
                for name, val in row["periods"].items():
                    tid = f"person-period-{name}-due-total"
                    self.emit(f"await expect({rv}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
                if self.n >= RULES["carried"]:
                    for name, val in row["carried"].items():
                        tid = f"person-period-{name}-carried"
                        self.emit(f"await expect({rv}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
            for cvar, cells in row["claims"]:
                if not cvar:
                    continue
                cv = f"{pg}.getByTestId(\"claim-row-\" + {cvar})"
                for cell in spec.get("claims") or []:
                    tid = f"claim-{cell}"
                    if tid not in cells:
                        continue
                    val = cells[tid]
                    if isinstance(val, list):
                        self.emit(f"await expect({cv}.getByTestId({ts(tid + '-line')})).toHaveText({ts(val)});")
                    elif tid == "claim-number" and cvar in self.raced and val in self.raced[cvar]:
                        self.emit(f"await expect({cv}.getByTestId({ts(tid)})).toHaveText(/^({'|'.join(self.raced[cvar])})$/);")
                    else:
                        self.emit(f"await expect({cv}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("rollups"):
            for tid, val in v["rollups"].items():
                if top_since(tid) > self.n:
                    continue
                self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("counters") and self.n >= HEADER_SINCE:
            for tid, val in v["header"].items():
                if top_since(tid) > self.n:
                    continue
                self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("periods"):
            for name, cells in v["periods"].items():
                pv = f"{pg}.getByTestId({ts('period-row-' + name)})"
                for tid, val in cells.items():
                    if top_since(tid) > self.n:
                        continue
                    self.emit(f"await expect({pv}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("rates") and self.n >= 7:
            for g, val in v["rates"].items():
                self.emit(f"await expect({pg}.getByTestId({ts('rate-current-' + g)})).toHaveText({ts(val)});")
        if spec.get("rate_rows") and self.n >= RULES["rate_versions"]:
            for rid, cells in v["rate_rows"].items():
                for tid, val in cells.items():
                    self.emit(f"await expect({pg}.getByTestId({ts(rid)}).getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("summary") and self.n >= 31:
            for tid, val in v["summary"].items():
                if top_since(tid) > self.n:
                    continue
                self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        for key in ("tags", "months"):
            if spec.get(key):
                for tid, val in v[key].items():
                    if top_since(tid) <= self.n:
                        self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("pools") and self.n >= hell.SINCE["pools"]:
            for name, (cells, members) in v["pools"].items():
                prow = f"{pg}.getByTestId({ts('pool-row-' + name)})"
                for tid, val in cells.items():
                    self.emit(f"await expect({prow}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
                for m, mc in members:
                    if m.kind == "person":
                        pv = self.m.people[m.key].var
                        if not pv:
                            continue
                        mrow = f"{pg}.getByTestId({ts('pool-member-' + name + '-')} + {pv})"
                    else:
                        mrow = f"{pg}.getByTestId({ts('pool-member-' + name + '-pool-' + m.key)})"
                    for tid, val in mc.items():
                        if tid == "pool-cut" and self.n < hell.SINCE["cuts"]:
                            continue
                        if tid.startswith("pool-cut-") and self.n < RULES["cut_history"]:
                            continue
                        self.emit(f"await expect({mrow}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("crews") and self.n >= hell.SINCE["crews"]:
            for name, cells in v["crews"].items():
                crow = f"{pg}.getByTestId({ts('crew-row-' + name)})"
                for tid, val in cells.items():
                    self.emit(f"await expect({crow}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        for key in ("calendar", "dash"):
            if spec.get(key):
                for tid, val in v[key].items():
                    if top_since(tid) <= self.n:
                        self.emit(f"await expect({pg}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("roles") and self.n >= RULES["asof_roles"]:
            for rid, val in v["roles"].items():
                self.emit(f"await expect({pg}.getByTestId({ts(rid)}).getByTestId(\"role-value\")).toHaveText({ts(val)});")
        if spec.get("notes") and self.n >= hell.SINCE["notes"]:
            self.emit(f"await expect({pg}.getByTestId(\"note-line\")).toHaveText({ts(v['notes'])});")
        if spec.get("plans") and self.n >= hell.SINCE["plans"]:
            for var, cells in v["plans"].items():
                prow = f"{pg}.getByTestId(\"plan-row-\" + {var})"
                for tid, val in cells.items():
                    if tid == "plan-next-dates" and self.n < hell.SINCE["plan_preview"]:
                        continue
                    if tid == "plan-paused" and self.n < RULES["plan_pause"]:
                        continue
                    if tid == "plan-history":
                        if self.n >= RULES["plan_history"]:
                            self.emit(f"await expect({prow}.getByTestId(\"plan-change-line\")).toHaveText({ts(val)});")
                        continue
                    self.emit(f"await expect({prow}.getByTestId({ts(tid)})).toHaveText({ts(val)});")
        if spec.get("audit") and self.n >= 6:
            body = ",\n      ".join(tpl(line) for line in self.m.audit_text(self.n))
            self.emit(f"await ui.expectAudit({self.sheet_expr(self.m.sheet)}, [\n      {body}\n    ]);")


def render_test(n: int, k: int, script: list, off=(), lenient: bool = False) -> list[str] | None:
    """The body lines of one test: a script run through the model at k. A story script that
    refers to a row the app never created is a defect (None under ablation, an error otherwise);
    a generated scenario drops that step instead, since a later rule may refuse an earlier
    creation and the scenario must still be valid at every later checkpoint."""
    r = Renderer(n, k, off)
    for st in script:
        try:
            r.step(st)
        except (KeyError, StopIteration) as e:
            if lenient:
                continue
            if off:
                return None
            if isinstance(e, HiddenRow):
                raise RuntimeError(f"cp{n:02d} script at k={k}: {e.args[0]}")
            raise RuntimeError(f"cp{n:02d} script at k={k}: step {st!r} refers to a missing row ({e!r})")
    return r.lines


@lru_cache(maxsize=None)
def render_tests(n: int, k: int, off: frozenset = frozenset()) -> tuple:
    """(title, lines) per test of checkpoint n's spec at k: the story, then the generated ones."""
    title = SLUG[n].replace("-", " ")
    out = [(title, render_test(n, k, SCRIPTS[n](k), off))]
    for i, script in enumerate(hell_gen.scenarios(n), 1):
        out.append((f"{title} scenario {i}", render_test(n, k, script, off, lenient=True)))
    return tuple((t, None if body is None else tuple(body)) for t, body in out)


def render(n: int, k: int, off=()) -> str:
    """The spec file of checkpoint n rendered at checkpoint k."""
    tests = render_tests(n, k, frozenset(off))
    title = SLUG[n].replace("-", " ")
    lines = ["import { test, expect } from '@playwright/test';",
             "import * as ui from '../support/ui';",
             "",
             "test.setTimeout(240_000);",
             f"test.describe({ts(title)}, () => {{"]
    for t, body in tests:
        if body is None:
            return f"ABLATED {sorted(off)} breaks the story of cp{n:02d}"
        lines.append(f"  test({ts(t)}, {{ tag: '@functionality' }}, async ({{ browser }}) => {{")
        lines.append("    const sheet = ui.sheetId();")
        lines.extend(body)
        lines.append("  });")
    lines += ["});", ""]
    return "\n".join(lines)


# ---- density: which rules a checkpoint's own spec makes depend on each other ------------------

_VALUE = re.compile(r"^(?P<key>.*?)\.(?:toHaveText|toBe|toEqual|toHaveCount)\((?P<val>.*)\);$")


def cells(tests: tuple) -> dict:
    """{cell key: value} over a spec's tests: every asserted locator or call and its expected
    value (an occurrence counter keeps repeated reads apart), plus each audit line by its text."""
    out: dict = {}
    seen: dict = {}
    for ti, (title, body) in enumerate(tests):
        if body is None:
            continue
        in_audit = in_view = False
        for line in (ln for chunk in body for ln in chunk.split("\n")):
            line = line.strip()
            if in_audit or in_view:
                if line.startswith("]);"):
                    in_audit = in_view = False
                    continue
                key = f"{ti}:{'audit' if in_audit else 'view'}:{line.rstrip(',')}"
                seen[key] = seen.get(key, 0) + 1
                out[f"{key}#{seen[key]}"] = "present"
                continue
            if line.startswith("await ui.expectAudit("):
                in_audit = True
                continue
            if line.startswith(("await ui.expectAuditView(", "await ui.expectClaimTimeline(")):
                in_view = True
                continue
            m = _VALUE.match(line)
            if m:
                key, val = f"{ti}:{m.group('key')}", m.group("val")
            elif line.startswith("const ") and "ui.must(" in line:
                key, val = f"{ti}:{line.split('= ui.must(', 1)[1].rstrip(');')}", "created"
            else:
                continue
            seen[key] = seen.get(key, 0) + 1
            out[f"{key}#{seen[key]}"] = val
    return out


def _cells_off(n: int, off: frozenset) -> dict:
    return cells(render_tests(n, n, off))


def interacts(n: int, a: str, b: str, base: dict, only_a: dict, only_b: dict) -> tuple[bool, bool]:
    """Whether a and b interact in cp n's own spec, on screen cells and on audit lines: a value
    both move alone, or one moves alone and the other changes how, or neither moves alone but
    both together do."""
    both = _cells_off(n, frozenset((a, b)))
    screen = audit = False
    for key in set(base) | set(only_a) | set(only_b) | set(both):
        v0, va, vb, vab = base.get(key), only_a.get(key), only_b.get(key), both.get(key)
        a_moves, b_moves = va != v0, vb != v0
        hit = (a_moves and b_moves) or (a_moves and vab != va) or (b_moves and vab != vb) \
            or (not a_moves and not b_moves and vab != v0)
        if hit:
            if ":audit:" in key:
                audit = True
            else:
                screen = True
            if screen and audit:
                break
    return screen, audit


def density(n: int, full: bool = False) -> dict:
    """The interaction report of checkpoint n's own spec. By default the pairs tried are those of
    each rule the checkpoint introduces against every earlier rule (what the DEGREE check reads);
    `full` tries every pair of rules in force, which is quadratic in the rules and only worth it
    for a one-off report."""
    rules = [r for r, since in RULES.items() if since <= n]
    base = _cells_off(n, frozenset())
    singles = {r: _cells_off(n, frozenset((r,))) for r in rules}
    biting = [r for r in rules if singles[r] != base]
    new = [r for r in rules if RULES[r] == n]
    pairs_screen, pairs_audit = [], []
    if full:
        tried = list(combinations(rules, 2))
    else:
        tried = [(a, b) for a in new for b in rules if RULES[b] < n]
    for a, b in tried:
        sc, au = interacts(n, a, b, base, singles[a], singles[b])
        if sc:
            pairs_screen.append((a, b))
        if au:
            pairs_audit.append((a, b))
    partners = {}
    for r in new:
        partners[r] = sorted({x for pair in pairs_screen + pairs_audit for x in pair
                              if r in pair and x != r and RULES[x] < n})
    possible = len(tried)
    return {"n": n, "rules": rules, "biting": biting, "screen": pairs_screen, "audit": pairs_audit,
            "possible": possible, "new": new, "partners": partners, "full": full}


def density_md(reports: list[dict]) -> str:
    out = ["# Interaction density of the stream (GENERATED by harness.stream_build; do not edit)",
           "",
           "Two rules interact at a checkpoint when a value asserted by that checkpoint's own spec",
           "depends on both (see harness/stream_build.py). `pairs` counts interacting pairs among the",
           "pairs tried (each rule the checkpoint introduces against every earlier rule; every pair in",
           "force under --full-density), on screen cells and on audit lines; `density` is screen pairs",
           "over the pairs tried; `degree` is how many earlier rules each new rule interacts with.",
           "",
           "| cp | type | in force | biting | screen pairs | audit pairs | possible | density | new rule: degree (partners) |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in reports:
        n = r["n"]
        if not r["new"] and not r.get("full"):
            dens = ""
            out.append(f"| {n} | {TYPE[n][0].upper()} | {len(r['rules'])} | {len(r['biting'])} | | | | | |")
            continue
        newcol = "; ".join(f"{k}: {len(v)} ({', '.join(v)})" for k, v in r["partners"].items()) or ""
        dens = f"{len(r['screen']) / r['possible']:.2f}" if r["possible"] else ""
        out.append(f"| {n} | {TYPE[n][0].upper()} | {len(r['rules'])} | {len(r['biting'])} | {len(r['screen'])} | "
                   f"{len(r['audit'])} | {r['possible']} | {dens} | {newcol} |")
    return "\n".join(out) + "\n"


def own_path(n: int) -> str:
    return f"acceptance/specs/cp{n:02d}_{SLUG[n]}.spec.ts"


def copy_path(n: int, prior: int) -> str:
    return f"acceptance/specs/cp{n:02d}/cp{prior:02d}_{SLUG[prior]}.spec.ts"


def check_n(n: int) -> dict:
    """Everything the build needs of checkpoint n, computed in one process so the renders it
    shares (every prior at n and at n-1) are cached together: its own spec, which priors it
    changes (and their copies when it is mutative), its ablation problems and the rules it
    leaves unexercised."""
    lo = COVERAGE[0]
    # one checkpoint's renders at a time: a worker that kept every render it made across the
    # checkpoints it handled grew to gigabytes over a 250-checkpoint stream
    render_tests.cache_clear()
    files = {own_path(n): render(n, n)}
    changed = []
    for prior in range(lo, n):
        before, after = render(prior, n - 1), render(prior, n)
        if before != after:
            changed.append(prior)
            if TYPE[n] == "mutative":
                files[copy_path(n, prior)] = after
    problems = []
    if TYPE[n] == "additive" and changed:
        problems.append(f"cp{n:02d} is additive but changes the spec of cp"
                        + ", cp".join(f"{p:02d}" for p in changed))
    if TYPE[n] == "mutative" and not changed:
        problems.append(f"cp{n:02d} is mutative but changes no prior spec")
    rules = [r for r, since in RULES.items() if since == n]
    for r in rules:
        if render(n, n, off={r}) == files[own_path(n)]:
            problems.append(f"cp{n:02d} own spec does not exercise its rule {r!r}")
    if TYPE[n] == "mutative":
        for prior in changed:
            if rules and all(render(prior, n, off={r}) == files[copy_path(n, prior)] for r in rules):
                problems.append(f"cp{n:02d} copy of cp{prior:02d} exercises none of {rules}")
    idle = [r for r, since in RULES.items() if since <= n and render(n, n, off={r}) == files[own_path(n)]]
    return {"n": n, "files": files, "changed": changed, "problems": problems, "idle": idle}


def _density_job(args):
    n, full = args
    render_tests.cache_clear()
    return density(n, full)


def build(check_only: bool, with_density: bool = True, jobs: int = 1, hi: int | None = None,
          full_density: bool = False, quiet: bool = False) -> int:
    lo, top = COVERAGE
    hi = min(hi, top) if hi else top
    problems: list[str] = []
    files: dict[str, str] = {}
    derived: dict[int, list[int]] = {}
    quiet_rules = {}

    ns = list(range(lo, hi + 1))
    if jobs > 1:
        with Pool(jobs) as pool:
            checks = pool.map(check_n, ns, chunksize=1)
    else:
        checks = [check_n(n) for n in ns]
    for c in checks:
        n = c["n"]
        files.update(c["files"])
        problems += c["problems"]
        if TYPE[n] == "mutative":
            derived[n] = c["changed"]
        if c["idle"]:
            quiet_rules[n] = c["idle"]

    # density: the pressure each checkpoint puts on the rules already in force
    reports = []
    if with_density:
        if jobs > 1:
            with Pool(jobs) as pool:
                reports = pool.map(_density_job, [(n, full_density) for n in ns], chunksize=1)
        else:
            reports = [density(n, full_density) for n in ns]
        for rep in reports:
            n = rep["n"]
            if n >= MIN_DEGREE_FROM:
                for r, partners in rep["partners"].items():
                    if len(partners) < MIN_DEGREE:
                        problems.append(f"cp{n:02d} rule {r!r} interacts with only {len(partners)} earlier "
                                        f"rule(s) ({', '.join(partners) or 'none'}); {MIN_DEGREE} needed")
            if rep["new"]:
                print(f"  cp{n:02d} density: {len(rep['screen'])}/{rep['possible']} screen pairs, "
                      f"{len(rep['audit'])} audit pairs, biting {len(rep['biting'])}/{len(rep['rules'])}"
                      + "".join(f"; {r} crosses {len(ps)}" for r, ps in rep["partners"].items()), flush=True)

    # stale files
    stale = []
    if hi == top:
        for root, _dirs, names in os.walk(SPECS_DIR):
            for fn in names:
                rel = os.path.relpath(os.path.join(root, fn), HARNESS_ROOT)
                if rel not in files:
                    stale.append(rel)

    print(f"stream: cp{lo:02d}-cp{hi:02d}, {sum(1 for n in TYPE if TYPE[n] == 'mutative' and n <= hi)} mutatives, "
          f"{len(files)} spec files ({len(files) - (hi - lo + 1)} ripple copies)")
    if not quiet:
        for n, idle in quiet_rules.items():
            print(f"  cp{n:02d} leaves unexercised: {', '.join(idle)}")
    if stale:
        print(f"\nSTALE: {len(stale)} file(s) under acceptance/specs are not part of this stream. "
              "Remove them first:\n  git rm -rq acceptance/specs && git checkout -- . ; "
              "or: cd acceptance/specs && git rm -rq " + " ".join(sorted(stale)[:8]) + " ...")
        problems.append("stale spec files present")
    if problems:
        print("\nFAIL:")
        for p in problems:
            print(f"  - {p}")
        return 1
    if check_only or hi != top:
        print("OK (check only, nothing written)" if check_only else
              f"OK through cp{hi:02d} (a partial build writes nothing)")
        return 0

    for rel, text in files.items():
        path = os.path.join(HARNESS_ROOT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
    with open(os.path.join(HARNESS_ROOT, "checkpoints.yaml"), "w") as fh:
        fh.write(checkpoints_yaml(derived))
    if reports:
        with open(os.path.join(HARNESS_ROOT, "acceptance", "DENSITY.md"), "w") as fh:
            fh.write(density_md(reports))
    print(f"wrote {len(files)} specs, checkpoints.yaml" + (" and acceptance/DENSITY.md" if reports else ""))
    return 0


def checkpoints_yaml(derived: dict[int, list[int]]) -> str:
    lo, hi = COVERAGE
    out = ["# GENERATED by harness.stream_build from the reference model harness/oracle/hell.py and the",
           "# scripts in harness/oracle/hell_scripts.py: edit those, then rebuild. Never hand-edit.",
           f"# cp{lo:02d}-cp{hi:02d} in acts of fifty (docs/PLAN.md §4), cadence 3:1 (mutative when n % 4 == 0);",
           "# each spec: a story test plus the generated scenarios of harness/oracle/hell_gen.py.",
           "checkpoints:"]
    for n in range(lo, hi + 1):
        out.append(f"  - id: cp{n:02d}_{SLUG[n]}")
        out.append(f"    type: {TYPE[n]}")
        out.append(f"    area: {hell.AREA[n]}")
        if n in hell.ALGORITHM:
            out.append(f"    algorithm: {hell.ALGORITHM[n]}")
        if TYPE[n] == "mutative":
            out.append(f"    mutates: [{', '.join(str(p) for p in derived[n])}]")
        out.append(f"    test: {own_path(n)}")
        out.append("    request: |")
        for line in REQUESTS[n].strip().splitlines():
            out.append(f"      {line}".rstrip())
        out.append("")
    return "\n".join(out)


def density_only(jobs: int, full: bool) -> int:
    """The density metric over the whole stream and acceptance/DENSITY.md, without the build's
    other checks (for a stream already built and checked)."""
    lo, hi = COVERAGE
    ns = list(range(lo, hi + 1))
    with Pool(jobs) as pool:
        reports = pool.map(_density_job, [(n, full) for n in ns], chunksize=1)
    problems = []
    for rep in reports:
        if rep["n"] >= MIN_DEGREE_FROM:
            for r, partners in rep["partners"].items():
                if len(partners) < MIN_DEGREE:
                    problems.append(f"cp{rep['n']:02d} rule {r!r} interacts with only {len(partners)} earlier rule(s)")
    with open(os.path.join(HARNESS_ROOT, "acceptance", "DENSITY.md"), "w") as fh:
        fh.write(density_md(reports))
    print("wrote acceptance/DENSITY.md")
    if problems:
        print("\nFAIL:")
        for p in problems:
            print(f"  - {p}")
        return 1
    return 0


def check_stories(lo: int, hi: int) -> int:
    """Render every story of [lo, hi] at its own checkpoint and at every later one through hi: the
    quick check, before the full build, that no later rule refuses a story's arrangement or
    reaches a row the user cannot see."""
    bad = 0
    for n in range(lo, hi + 1):
        for k in range(n, hi + 1):
            try:
                render_test(n, k, SCRIPTS[n](k))
            except Exception as e:                       # noqa: BLE001 - reported, the loop goes on
                print(f"cp{n:02d} at k={k}: {type(e).__name__}: {str(e)[:300]}")
                bad += 1
                break
    print("stories: ok" if not bad else f"stories: {bad} broken")
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--check", action="store_true", help="verify only; write nothing")
    ap.add_argument("--no-density", action="store_true", help="skip the pairwise interaction metric")
    ap.add_argument("--full-density", action="store_true",
                    help="try every pair of rules in force, not only the new rules' pairs")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1),
                    help="processes for the per-checkpoint checks and the density metric")
    ap.add_argument("--to", type=int, help="check only through this checkpoint (writes nothing)")
    ap.add_argument("--quiet", action="store_true", help="do not list the rules each spec leaves idle")
    ap.add_argument("--stories", action="store_true", help="only render every story at every later checkpoint")
    ap.add_argument("--density-only", action="store_true",
                    help="only compute the density metric and write acceptance/DENSITY.md (the specs must be built)")
    args = ap.parse_args(argv)
    if args.stories:
        return check_stories(COVERAGE[0], min(args.to, COVERAGE[1]) if args.to else COVERAGE[1])
    if args.density_only:
        return density_only(args.jobs, args.full_density)
    cfg = yaml.safe_load(open(os.path.join(HARNESS_ROOT, args.config))) or {}
    if cfg.get("checkpoints_file", "checkpoints.yaml") != "checkpoints.yaml":
        print("error: this builder writes checkpoints.yaml", file=sys.stderr)
        return 2
    return build(args.check, with_density=not args.no_density, jobs=args.jobs, hi=args.to,
                 full_density=args.full_density, quiet=args.quiet)


if __name__ == "__main__":
    sys.exit(main())
