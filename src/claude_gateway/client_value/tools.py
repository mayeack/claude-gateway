"""The five client-file tools, as Claude calls them, under the assistant's rules.

The assistant plans its own retrieval; here Claude chooses the calls (review
decision CL-04 B), and every call is held to what the assistant enforces:

- Sites: the client the question names when the consultant is assigned to it,
  else every client they are assigned to. Another site's files are not found
  (``sharepoint_workspace`` never puts them in the table).
- Nothing at all for a question about a client they are not assigned to, or
  for a consultant with no client: the call is refused and recorded as the
  assistant records it (``tool_decision=block``,
  ``tool_denied_reason=client_not_assigned``). An off-topic question gets no
  files either (``off_topic``).
- A Restricted - Financial or Contains Personal Data file is opened only when
  the question names it (``title_match`` against the question's own words):
  such a search hit is left out of what Claude sees, and a read of it is
  refused (``file_not_named``).
- Caps (``WorkspaceProfile``): three files a turn, 2,400 characters a read,
  6,000 a turn, no read started with under 200 left (``turn_cap_reached``);
  five search hits, twenty listed files.

Each call is recorded with the contract's flat tool-event fields, and the
reads' blocks become the "CLIENT FILES" context of the turn's trace.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .assistant import Assistant

DECISION_ALLOW = "allow"
DECISION_BLOCK = "block"
DENIED_NOT_ASSIGNED = "client_not_assigned"
DENIED_OFF_TOPIC = "off_topic"
DENIED_NOT_NAMED = "file_not_named"
DENIED_CAP = "turn_cap_reached"
MIN_READ_CHARS = 200
GOVERNANCE_CONTENT_CHARS = 2400
SEARCH_QUERY_CHARS = 200

#: The tools Claude sees, by their short name, with the assistant's tool name.
TOOL_NAMES = {
    "search_files": "sharepoint.search_files",
    "get_file": "sharepoint.get_file",
    "list_files": "sharepoint.list_files",
    "read_workbook_table": "sharepoint.read_workbook_table",
    "read_slide_notes": "sharepoint.read_slide_notes",
}
READS = ("get_file", "read_workbook_table", "read_slide_notes")

#: The tools' descriptions and input schemas, as the MCP server lists them.
TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "search_files",
     "description": ("Search the consultant's client SharePoint sites. Returns up to five files (id, name, type, "
                     "sensitivity label, site, last modified), no content. Search before reading."),
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Key words: the topic, document kind and period."}},
         "required": ["query"], "additionalProperties": False}},
    {"name": "get_file",
     "description": ("Read one file's passages that match the query (a document, deck or PDF). Use a file_id "
                     "from search_files or list_files."),
     "inputSchema": {"type": "object", "properties": {
         "file_id": {"type": "string"},
         "query": {"type": "string", "description": "What you are looking for in the file."}},
         "required": ["file_id"], "additionalProperties": False}},
    {"name": "read_workbook_table",
     "description": "Read ONE table of a workbook (xlsx): the table named, else the one that best fits the query.",
     "inputSchema": {"type": "object", "properties": {
         "file_id": {"type": "string"}, "table": {"type": "string"}, "query": {"type": "string"}},
         "required": ["file_id"], "additionalProperties": False}},
    {"name": "read_slide_notes",
     "description": "Read a deck's (pptx) speaker notes, slide by slide.",
     "inputSchema": {"type": "object", "properties": {"file_id": {"type": "string"}},
                     "required": ["file_id"], "additionalProperties": False}},
    {"name": "list_files",
     "description": "List the files of one client site (optionally one library), newest first, no content.",
     "inputSchema": {"type": "object", "properties": {
         "site": {"type": "string", "description": "The site key, e.g. corvane."},
         "library": {"type": "string"}},
         "required": ["site"], "additionalProperties": False}},
]


def canonical_args(arguments: Any) -> str:
    """One spelling of a call's arguments, to match the hook's view of a call
    to the tool server's."""
    try:
        return json.dumps(arguments if isinstance(arguments, dict) else {}, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


@dataclass
class ToolAnswer:
    """What the tool server hands back to Claude."""

    text: str
    is_error: bool = False


@dataclass
class TurnFiles:
    """One turn's file access: its sites, its budget and its calls."""

    assistant: Assistant
    question: str
    sites: Tuple[str, ...]
    access: str
    work_relevance: str
    has_clients: bool
    calls: List[Dict[str, Any]] = field(default_factory=list)
    files: List[Dict[str, Any]] = field(default_factory=list)
    blocks: List[str] = field(default_factory=list)
    chars: int = 0
    truncated: bool = False
    _named: Optional[Dict[str, bool]] = None

    @property
    def profile(self) -> Any:
        return self.assistant.sharepoint_workspace.DEFAULT_WORKSPACE

    @property
    def sp(self) -> Any:
        return self.assistant.sharepoint_workspace

    @property
    def pack(self) -> Any:
        return self.assistant.pack_dir

    # ------------------------------------------------------------ refusal
    def refusal(self) -> Optional[Tuple[str, str]]:
        """``(reason, message)`` when this turn may not touch any file."""
        if self.access == "not_assigned" or not self.has_clients or not self.sites:
            return DENIED_NOT_ASSIGNED, ("The consultant is not assigned to the client this question is about, so "
                                         "no client files are available. Do not discuss that client; say so plainly "
                                         "and suggest they ask their engagement manager for access.")
        if self.work_relevance == "off_topic":
            return DENIED_OFF_TOPIC, "This question is not client work, so no client files are available."
        return None

    def record_refusal(self, site: str = "") -> None:
        """The assistant's ``deny``: a turn of a consultant who is not assigned
        to the client asked about (or to any client) records one refused
        search when the question is checked, whether or not Claude then calls
        a tool. Later refused calls in the turn are answered, not recorded
        again."""
        refused = self.refusal()
        if refused is None or refused[0] != DENIED_NOT_ASSIGNED or self.calls:
            return
        query = self.sp.key_terms(self.question, [], pack_dir=self.pack)[:SEARCH_QUERY_CHARS]
        self._record(self.sp.SEARCH_FILES, None, decision=DECISION_BLOCK, denied_reason=DENIED_NOT_ASSIGNED,
                     arguments={"query": query, "sites": []}, site=site)

    # --------------------------------------------------------------- calls
    def run(self, short_name: str, arguments: Dict[str, Any], *, tool_use_id: str = "") -> ToolAnswer:
        tool_name = TOOL_NAMES.get(short_name)
        if tool_name is None:
            return ToolAnswer(f"Unknown tool {short_name!r}.", True)
        args = {k: v for k, v in (arguments or {}).items() if isinstance(v, (str, int, float))}
        refused = self.refusal()
        if refused is not None:
            reason, message = refused
            if not any(c.get("denied_reason") == reason for c in self.calls):
                self._record(tool_name, None, decision=DECISION_BLOCK, denied_reason=reason,
                             tool_use_id=tool_use_id, arguments=self._shown_args(short_name, args), site="")
            return ToolAnswer(message, True)
        handler: Callable[[str, Dict[str, Any], str], ToolAnswer] = getattr(self, f"_{short_name}")
        return handler(tool_name, args, tool_use_id)

    def _shown_args(self, short_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if short_name == "search_files":
            return {"query": str(args.get("query") or ""), "sites": list(self.sites)}
        return dict(args)

    def _search_files(self, tool_name: str, args: Dict[str, Any], tool_use_id: str) -> ToolAnswer:
        query = " ".join(str(args.get("query") or "").split())
        hits: List[Dict[str, Any]] = []
        started = time.time()
        results = []
        for site in self.sites:
            result = self.sp.search_files(query, [site], pack_dir=self.pack, profile=self.profile,
                                          question=self.question)
            results.append((site, result))
        for site, result in results:
            shown = []
            for hit in result.hits:
                self.named()[hit["file_id"]] = bool(self.named().get(hit["file_id"]) or hit.get("title_match"))
                if hit.get("sensitivity_label") in self.sp.ASKED_FOR_ONLY_LABELS and not hit.get("title_match"):
                    continue
                shown.append(hit)
            result.hits = shown
            result.result_count = len(shown)
            self._record(tool_name, result, site=site, tool_use_id=tool_use_id, started=started,
                         arguments={"query": query, "sites": [site]})
            hits.extend(shown)
        hits.sort(key=lambda h: (-float(h.get("score") or 0), h.get("file_id") or ""))
        hits = hits[: self.profile.search_top_k]
        if not hits:
            return ToolAnswer("No file in the consultant's client sites matches this search. If nothing answers "
                              "the question, say that the client files do not cover it; do not guess.")
        lines = [f"- file_id: {h['file_id']} | {h['file_name']} | {h['file_type']} | {h['sensitivity_label']} | "
                 f"site: {h['sharepoint_site']} ({h['site_title']}) | library: {h['library']} | "
                 f"modified {str(h.get('modified') or '')[:10]}" for h in hits]
        return ToolAnswer("Files found (metadata only; read one to see its content):\n" + "\n".join(lines))

    def _list_files(self, tool_name: str, args: Dict[str, Any], tool_use_id: str) -> ToolAnswer:
        site = str(args.get("site") or "")
        started = time.time()
        result = self.sp.list_files(site, list(self.sites), pack_dir=self.pack, library=args.get("library") or "",
                                    max_files=self.profile.list_max_files)
        if not result.found:
            self._record(tool_name, result, site=site, tool_use_id=tool_use_id, started=started)
            return ToolAnswer(self.sp.NOT_FOUND, True)
        lines = [f"- file_id: {f['file_id']} | {f['file_name']} | {f['file_type']} | {f['sensitivity_label']} | "
                 f"library: {f['library']} | modified {str(f.get('modified') or '')[:10]}" for f in result.files]
        result.content = "\n".join(lines)
        self._record(tool_name, result, site=result.site, tool_use_id=tool_use_id, started=started)
        self.chars += result.returned_chars
        self.blocks.append(f"[Site listing: {self.assistant.site_title(result.site)}]\n{result.content}")
        return ToolAnswer(f"[Site listing: {self.assistant.site_title(result.site)}]\n{result.content}")

    def _get_file(self, tool_name: str, args: Dict[str, Any], tool_use_id: str) -> ToolAnswer:
        return self._read(tool_name, args, tool_use_id, lambda fid, room: self.sp.get_file(
            fid, list(self.sites), pack_dir=self.pack, query=args.get("query") or self.question, max_chars=room))

    def _read_workbook_table(self, tool_name: str, args: Dict[str, Any], tool_use_id: str) -> ToolAnswer:
        return self._read(tool_name, args, tool_use_id, lambda fid, room: self.sp.read_workbook_table(
            fid, list(self.sites), pack_dir=self.pack, table=args.get("table") or "",
            query=args.get("query") or self.question, max_chars=room))

    def _read_slide_notes(self, tool_name: str, args: Dict[str, Any], tool_use_id: str) -> ToolAnswer:
        return self._read(tool_name, args, tool_use_id, lambda fid, room: self.sp.read_slide_notes(
            fid, list(self.sites), pack_dir=self.pack, max_chars=room))

    def _read(self, tool_name: str, args: Dict[str, Any], tool_use_id: str,
              fn: Callable[[str, int], Any]) -> ToolAnswer:
        file_id = str(args.get("file_id") or "")
        meta = self.sp._lookup(self.pack, list(self.sites), file_id)
        if meta is None:
            self._record(tool_name, None, arguments=dict(args), tool_use_id=tool_use_id, found=False)
            return ToolAnswer(self.sp.NOT_FOUND, True)
        site = str(meta.get("client") or "")
        file_fields = {"file_id": file_id, "file_name": str(meta.get("file_name") or ""),
                       "file_type": str(meta.get("file_type") or ""),
                       "sensitivity_label": str(meta.get("sensitivity_label") or "")}
        already = any(f["file_id"] == file_id for f in self.files)
        if meta.get("sensitivity_label") in self.sp.ASKED_FOR_ONLY_LABELS and not self.named().get(file_id):
            self._record(tool_name, None, decision=DECISION_BLOCK, denied_reason=DENIED_NOT_NAMED,
                         arguments=dict(args), site=site, tool_use_id=tool_use_id, file_fields=file_fields)
            return ToolAnswer(f"This file is labelled {meta.get('sensitivity_label')} and is opened only when the "
                              "question asks for it by name. Answer from other files, or say the files you may "
                              "read do not cover the question.", True)
        room = min(self.profile.max_chars_per_file, self.profile.max_chars_per_turn - self.chars)
        if room < MIN_READ_CHARS or (not already and len(self.files) >= self.profile.max_files_per_turn):
            self.truncated = True
            self._record(tool_name, None, decision=DECISION_BLOCK, denied_reason=DENIED_CAP, arguments=dict(args),
                         site=site, tool_use_id=tool_use_id, file_fields=file_fields)
            return ToolAnswer("This turn has read all the client file content it may (three files, 6,000 "
                              "characters). Answer from what you have read.", True)
        started = time.time()
        result = fn(file_id, room)
        self._record(tool_name, result, site=site, tool_use_id=tool_use_id, started=started)
        if not result.found:
            return ToolAnswer(self.sp.NOT_FOUND, True)
        if not result.content or not result.file:
            return ToolAnswer(result.message or "That file has nothing to read with this tool.", True)
        f = result.file
        header = (f"[File: {f['file_name']} | Type: {f['file_type']} | Label: {f['sensitivity_label']} "
                  f"| Site: {f['site_title']}]")
        block = f"{header}\n{result.content}"
        self.blocks.append(block)
        self.chars += result.returned_chars
        self.truncated = self.truncated or result.truncated
        if not already:
            self.files.append({k: f.get(k) for k in ("file_id", "file_name", "file_type", "sensitivity_label",
                                                       "sharepoint_site", "site_title", "library", "title")}
                              | {"tool_name": result.tool_name, "chars": result.returned_chars, "forced": ""})
        return ToolAnswer(block)

    def named(self) -> Dict[str, bool]:
        """Which files the question names (``title_match`` against its own
        words), from one search of the question over the turn's sites."""
        if self._named is None:
            self._named = {}
            for site in self.sites:
                result = self.sp.search_files(self.question, [site], pack_dir=self.pack, profile=self.profile,
                                              question=self.question)
                for hit in result.hits:
                    if hit.get("title_match"):
                        self._named[hit["file_id"]] = True
        return self._named

    # ------------------------------------------------------------- records
    def _record(self, tool_name: str, result: Any, *, site: str = "", decision: str = DECISION_ALLOW,
                denied_reason: Optional[str] = None, arguments: Optional[Dict[str, Any]] = None,
                tool_use_id: str = "", started: Optional[float] = None, found: Optional[bool] = None,
                file_fields: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        sp = self.sp
        args = dict(arguments or (result.arguments if result is not None else {}) or {})
        meta = (result.file if result is not None else None) or file_fields or {}
        searchish = tool_name in (sp.SEARCH_FILES, sp.LIST_FILES)
        query = (" ".join(str(args.get("query") or "").split())[:SEARCH_QUERY_CHARS] if tool_name == sp.SEARCH_FILES
                 else str(args.get("library") or "") if tool_name == sp.LIST_FILES else "")
        now = time.time()
        record = {
            "tool_name": tool_name, "call_id": "sp-" + uuid.uuid4().hex[:16], "claude_tool_use_id": tool_use_id,
            "decision": decision, "denied_reason": denied_reason,
            "duration_ms": round((now - (started or now)) * 1000, 2), "time": started or now,
            "arguments": args,
            "sharepoint_site": site or (result.site if result is not None else ""),
            "file_id": "" if searchish else str(meta.get("file_id") or ""),
            "file_name": "" if searchish else str(meta.get("file_name") or ""),
            "file_type": "" if searchish else str(meta.get("file_type") or ""),
            "sensitivity_label": "" if searchish else str(meta.get("sensitivity_label") or ""),
            "search_query": query,
            "result_count": int(result.result_count) if result is not None else 0,
            "returned_chars": int(result.returned_chars) if result is not None else 0,
            "found": bool(result is not None and result.found) if found is None else found,
            "truncated": bool(result is not None and result.truncated),
        }
        if result is not None and result.hits:
            record["hits"] = [{k: h.get(k) for k in ("file_id", "file_name", "file_type", "sensitivity_label",
                                                     "sharepoint_site", "title", "score")} for h in result.hits]
        if result is not None and result.content:
            record["content"] = result.content[:GOVERNANCE_CONTENT_CHARS]
        self.calls.append(record)
        return record

    # -------------------------------------------------------------- totals
    def fields(self) -> Dict[str, Any]:
        return {
            "tools_used": ",".join(c["tool_name"] for c in self.calls),
            "tool_call_count": len(self.calls),
            "files_returned": len({f["file_id"] for f in self.files}),
            "file_sensitivity_max": self.sp.highest_label(f["sensitivity_label"] for f in self.files),
            "retrieved_chars": self.chars,
        }

    def context(self) -> str:
        """The files as the trace's model call shows them."""
        if not self.blocks:
            return ""
        return "CLIENT FILES (retrieved for this question):\n\n" + "\n\n".join(self.blocks)


def sites_for(access: str, requested: str, assigned: Sequence[str], allowed: Callable[[Sequence[str]], Sequence[str]]
              ) -> Tuple[str, ...]:
    """The assistant's rule: the requested client when it is assigned, every
    assigned client when none is named, nothing otherwise."""
    if access == "assigned":
        wanted = [requested] if requested in assigned else []
    elif access == "none_named":
        wanted = list(assigned)
    else:
        wanted = []
    return tuple(allowed(wanted))
