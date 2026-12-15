"""Build the graph the web page draws (GET /graph.json).

Nodes are sessions, repositories, branches, Jira tickets, PRs, Notion pages, Obsidian notes and their shared tags,
and recently edited files. Each node belongs to a work unit: a Jira epic or ticket, else a branch, else a
repository, else the session, Notion page or Obsidian note.
Activity sources carry `last_at` (last prompt, commit, ticket update, page or note edit); model.think() lights the rest.
"""
import time
from pathlib import Path

from . import ask, board, model
from .config import (ACTIVITY_SEC, BACKGROUND_SEC, DEFAULT_DAYS, FILES_PER_SESSION, FILES_SEC, FOCUS_SEC, HANDOFF,
                     JIRA_DONE, JIRA_TODO, LIVE_FILE_SEC, LIVE_SESSION_SEC, PROFILE_PERSONAL, PROFILE_WORK, PRS_PER_SESSION,
                     RUNNING_STALE_SEC, COMPANY_ROOTS, SESSIONS, SOURCES)
from .reflex import WORKFLOW
from .sources import github, notion, obsidian, remote
from .sources.claude_code import app_links, host_links, load_sessions, repo_of
from .sources.jira import BRANCH_KEY, TITLE_KEY, Jira
from .store import load_names, load_reflexes, read_cards
from .util import epoch

SCHEMA = 1
SKIP_BRANCHES = {"main", "master", "HEAD", "develop", ""}


def profile_of(cwd: str) -> str:
    return PROFILE_WORK if any(cwd.startswith(r) for r in COMPANY_ROOTS) else PROFILE_PERSONAL


UNIT_RANK = ("jira:", "branch:", "repo:")  # which unit survives a merge: a ticket, else a branch, else a repository
MERGE_MAX_SHARE = 3  # a PR or key named by more units than this is shared context, not the same work


def merge_units(units: dict, links: dict[str, set[str]]) -> dict[str, str]:
    """Join units that share a PR or a Jira key: the same work split across branches or sessions (a review
    loop on its own branch, a session that only names the PR). Mutates `units`; returns {absorbed: kept}.

    Joins are one hop only: a unit joins a unit it shares a PR or key with, never that unit's other partners,
    so a session that names many PRs cannot chain a week of work into one blob. A PR or key that more than
    MERGE_MAX_SHARE units name (a PR everyone reviews or mentions) joins nothing."""
    owners: dict[str, set[str]] = {}
    for u, tokens in links.items():
        if u in units:
            for t in tokens:
                owners.setdefault(t, set()).add(u)
    partners: dict[str, set[str]] = {u: set() for u in units}
    for us in owners.values():
        if 2 <= len(us) <= MERGE_MAX_SHARE:
            for u in us:
                partners[u] |= us - {u}
    rank = lambda u: next((i for i, p in enumerate(UNIT_RANK) if u.startswith(p)), len(UNIT_RANK))  # noqa: E731
    order = sorted(units, key=lambda u: (rank(u), -units[u]["updated"], u))  # best first
    pos = {u: i for i, u in enumerate(order)}
    groups: dict[str, list[str]] = {}
    for u in order:
        # Join the best partner that stays a unit of its own; otherwise stay one.
        kept = [v for v in partners[u] if v in groups and pos[v] < pos[u]]
        if kept:
            groups[min(kept, key=pos.get)].append(u)
        else:
            groups[u] = [u]
    moved = {}
    for keep, members in groups.items():
        if len(members) < 2:
            continue
        k = units[keep]
        for u in members:
            if u == keep:
                continue
            o = units.pop(u)
            if o["updated"] > k["updated"]:
                k["updated"], k["title"] = o["updated"], o["title"]
            k["glow"] = max(k["glow"], o["glow"])
            k["sessions"] += o["sessions"]
            k["keys"] = sorted(set(k["keys"]) | set(o["keys"]))
            k["working"] = k["working"] or o["working"]
            moved[u] = keep
    return moved


def reflex_of(s, reflexes: dict) -> str:
    """The PR url when thync started this session for a handed-off PR (it begins with '/<skill> <pr url>')."""
    first = s.prompts[0][1].split()
    return (first[1] if s.source == "claude_code" and len(first) > 1 and first[0].lstrip("/") in WORKFLOW.values()
            and first[1] in reflexes else "")


def build_graph(days: int = DEFAULT_DAYS) -> dict:
    now = time.time()
    window = days * 86400
    # Sessions on this machine, then those other machines' thync servers report (sources/remote.py).
    sessions = (load_sessions(now, window) if SESSIONS else []) + remote.sessions(now, window)
    claude_app = app_links() if sessions else {}
    ssh_app = host_links() if SESSIONS else {}
    # With session logs the sessions describe my work; commits would only add a unit per branch and merge.
    commits = github.my_commits() if "github" in SOURCES and not SESSIONS else []
    pages = notion.recent_pages(now) if "notion" in SOURCES else []
    notes = [n for n in (obsidian.recent_notes(now) if "obsidian" in SOURCES else []) if now - n["at"] <= window]
    # A file a session edited that is one of these notes joins the note instead of becoming a file node.
    note_at = {obsidian.same_file(n["path"]): f"obsidian:{n['vault']}:{n['rel']}" for n in notes}
    edited: dict[str, list[str]] = {}  # note -> sessions that edited it in the last FILES_SEC
    nodes: dict[str, dict] = {}
    edges: set[tuple[str, str]] = set()
    units: dict[str, dict] = {}
    activity = []
    jira = Jira()
    mine = jira.mine() if "jira" in SOURCES else {}
    reflexes = load_reflexes()
    links: dict[str, set[str]] = {}  # unit -> PRs and Jira keys its sessions touch, for merge_units()

    def node(nid, name, kind, profile, glow=0.0, roles=(), **detail):
        n = nodes.setdefault(nid, {"id": nid, "name": name, "kind": kind, "profile": profile,
                                   "glow": 0.0, "status": "active", "roles": [], "detail": {}})
        n["glow"] = max(n["glow"], glow)
        n["roles"] += [r for r in roles if r not in n["roles"]]
        n["detail"].update(detail)
        return nid

    def edge(a, b):
        if a != b:
            edges.add((min(a, b), max(a, b)))

    def unit(ukey, uname, title, profile, last, keys=(), glow=0.0, working=False, session=False):
        u = units.setdefault(ukey, {"id": ukey, "name": uname, "title": title, "keys": [], "profile": profile,
                                    "updated": 0, "glow": 0.0, "sessions": 0, "working": False})
        # With session logs, sessions alone order and title the units they are in; any other unit its own activity.
        if last > u["updated"] and (session or not SESSIONS or not u["sessions"]):
            u["updated"], u["title"] = int(last), title
        u["glow"] = max(u["glow"], glow)
        u["sessions"] += session
        u["keys"] = sorted(set(u["keys"]) | set(keys))
        u["working"] = u["working"] or working

    def unit_of(keys, repo, branch, own, title):
        """Work unit (id, name): Jira epic/ticket > branch > repository > `own`. Name: epic > ticket > title."""
        if keys:
            ukey, uname = jira.unit_of(keys[0])
            return ukey, title if uname == keys[0] else uname
        if branch:
            return f"branch:{repo}:{branch}", title
        return (f"repo:{repo}", repo) if repo else own

    def touch(nid, at, ukey, source=False, **detail):
        """Make a node an activity source, keeping the details of its latest activity. With session logs the
        sessions stay the only sources unless `source` says otherwise; commits, tickets and pages only add nodes."""
        d = nodes[nid]["detail"]
        if at >= d.get("at", 0):
            d.update(at=at, updated=int(at), unit=ukey, **detail)
            if source or not SESSIONS:
                d.update(last_at=at, act=model.retention(now - at))
        return nid

    def feed(at, kind, text, nid, title, profile):
        if now - at < ACTIVITY_SEC:
            activity.append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), "kind": kind, "text": text,
                             "session": nid, "title": title, "profile": profile})

    def ticket(key, profile, **extra):
        return node(f"jira:{key}", jira.name(key), "project", profile, kind_label="Jira 티켓", key=key,
                    text=jira.summary(key), jira_status=jira.status(key), url=jira.url(key), **extra)

    # Only treat ABC-123 in a title as a Jira key when the same prefix shows up in a branch name.
    prefixes = {k.split("-")[0].upper() for b in [s.branch for s, _, _ in sessions] + [c["branch"] for c in commits]
                for k in BRANCH_KEY.findall(b)} | {k.split("-")[0] for k in mine}

    # Review requests first, so their PR nodes keep the review role and details.
    for it in (github.review_requests() if "github" in SOURCES else []):
        if now - epoch(it["updated_at"]) > window:
            continue
        repo = it["repository_url"].rsplit("/", 1)[-1]
        fresh = now - epoch(it["updated_at"]) < 86400
        pid = node(f"pr:{it['html_url']}", f"{repo} #{it['number']}", "incident", PROFILE_WORK,
                   0.5 if fresh else 0.25, ("review",), kind_label="리뷰 요청", text=it["title"],
                   url=it["html_url"], author=(it.get("user") or {}).get("login", ""), updated=it["updated_at"],
                   repo=repo)
        edge(pid, node(f"repo:{repo}", repo, "repo", PROFILE_WORK, kind_label="저장소", repo=repo))
        for k in TITLE_KEY.findall(it["title"]):
            if k.split("-")[0] in prefixes:
                edge(pid, ticket(k, PROFILE_WORK))

    for s, last, subs in sessions:
        age = now - last
        recent_prompts = [p for p in s.prompts if epoch(p[0]) > now - FOCUS_SEC]
        waiting = s.waiting if s.waiting and now - epoch(s.waiting["at"]) < LIVE_SESSION_SEC else None
        if not waiting and not getattr(s, "host", ""):
            waiting = ask.held_for(s.id)  # a question hook holds it; the log gets it only once answered
        # A session waiting on my answer is my turn, not background work.
        claude_working = not waiting and ((s.claude_turn and age < RUNNING_STALE_SEC) or subs > 0)
        last_prompt_at = epoch(s.prompts[-1][0])
        # A session on another machine arrives with what only that machine knows (sources/remote.py).
        host = getattr(s, "host", "")
        reflex_url = s.reflex if host else reflex_of(s, reflexes)
        # Background: Claude is working and I have not prompted for BACKGROUND_SEC.
        running = bool((claude_working and now - last_prompt_at > BACKGROUND_SEC)
                       or (reflex_url and (claude_working or age < 30 * 60)))
        roles = ("running",) if running else ()
        glow = 0.7 if running else 0.0  # everything else gets its brightness from model.think()
        profile = s.profile if host and s.profile else profile_of(s.cwd)
        repo = s.repo if host else repo_of(s.cwd)
        answerable = s.answerable if host else bool(waiting) and ask.answerable(waiting["id"])
        title = s.title or s.ai_title or s.prompts[-1][1][:60]

        branch = "" if s.branch in SKIP_BRANCHES else s.branch
        keys = sorted({k.upper() for k in BRANCH_KEY.findall(branch)} |
                      {k for k in TITLE_KEY.findall(f"{s.title} {s.ai_title}") if k.split("-")[0] in prefixes})
        ukey, uname = unit_of(keys, repo, branch, (f"session:{s.id}", title), title)
        unit(ukey, uname, title, profile, last, keys, glow, running, session=True)

        # A remote session links only through this computer's Claude app (over SSH); its Codex app is elsewhere.
        app_here = claude_app.get(s.id) or ("" if host else s.app_url)
        # A session another computer's Claude app runs here over SSH opens in that app. That computer's thync may report
        # the same session as its own, so this holds for the copy with a host too.
        app_away = "" if app_here else ssh_app.get(s.id, "")
        sid = node(f"session:{s.id}", title, "workThread", profile, glow, roles,
                   kind_label="작업 세션", source=s.source, cwd=s.cwd, branch=s.branch, updated=int(last), working=running,
                   focus_prompts=len(recent_prompts), subagents=subs, claude_working=claude_working,
                   turn_ended=not waiting and not s.claude_turn and subs == 0,
                   last_at=last_prompt_at, first_at=epoch(s.prompts[0][0]), act=model.retention(age), reflex=reflex_url,
                   last_prompt=s.prompts[-1][1][:200], repo=repo, unit=ukey, host=host,
                   app_url=app_here or app_away, app_elsewhere=bool(app_away), web_url=s.web_url,
                   waiting=waiting and {**waiting, "answerable": answerable})

        if reflex_url:
            edge(sid, f"pr:{reflex_url}")
        if repo:
            edge(sid, node(f"repo:{repo}", repo, "repo", profile, kind_label="저장소", repo=repo))
        if branch:
            bid = node(f"branch:{repo}:{branch}", branch, "tool", profile, kind_label="브랜치", repo=repo, unit=ukey)
            edge(sid, bid)
            if repo:
                edge(bid, f"repo:{repo}")
        for k in keys:
            edge(sid, ticket(k, profile, repo=repo, unit=ukey))

        prs = sorted(((url, v) for url, v in s.prs.items() if now - epoch(v[0]) <= window),
                     key=lambda kv: kv[1][0])[-PRS_PER_SESSION:]
        for url, (_, prrepo, num) in prs:
            edge(sid, node(f"pr:{url}", f"{prrepo.split('/')[-1]} #{num}", "source", profile,
                           kind_label="PR", url=url, repo=repo, unit=ukey))
        # A PR in another repository is one this session reviewed or mentioned, not its own work: it joins nothing.
        links.setdefault(ukey, set()).update({f"pr:{url}" for url, (_, prrepo, _) in prs if prrepo.split("/")[-1] == repo}
                                             | {f"key:{k}" for k in keys}
                                             | ({f"pr:{reflex_url}"} if reflex_url else set()))

        # Files Claude edited in the last hour. One that is an Obsidian note joins the note, whatever the cap on
        # file nodes; a session on another machine edits that machine's files, not this vault.
        files = sorted(((fp, ts) for fp, ts in s.files.items() if epoch(ts) > now - FILES_SEC), key=lambda x: x[1])
        if note_at and not host:
            for fp, _ in files:
                note = note_at.get(obsidian.same_file(fp))
                if note and sid not in edited.setdefault(note, []):
                    edited[note].append(sid)
            files = [(fp, ts) for fp, ts in files if obsidian.same_file(fp) not in note_at]
        for fp, ts in files[-FILES_PER_SESSION:]:
            live = running and epoch(ts) > now - LIVE_FILE_SEC
            # The same path on two machines is two files.
            edge(sid, node(f"file:{host}:{fp}" if host else f"file:{fp}", Path(fp).name, "dailyNote", profile,
                           0.55 if live else 0.0, ("running",) if live else (), kind_label="파일", path=fp, at=ts,
                           repo=repo, unit=ukey, host=host))

        for ts, kind, text in s.events:
            if epoch(ts) > now - ACTIVITY_SEC:
                activity.append({"at": ts, "kind": kind, "text": text, "session": sid, "title": title,
                                 "profile": profile, "host": host})

    moved = merge_units(units, links)
    for n in nodes.values():
        if n["detail"].get("unit") in moved:
            n["detail"]["unit"] = moved[n["detail"]["unit"]]

    # My commits and pushes. The source is the branch; on a default branch the ticket named in the message, else
    # the repository.
    for c in sorted(commits, key=lambda c: epoch(c["at"])):
        at = epoch(c["at"])
        if now - at > window:
            continue
        owner, repo = c["slug"].split("/", 1)
        profile = PROFILE_PERSONAL if c.get("personal") else PROFILE_WORK
        branch = "" if c["branch"] in SKIP_BRANCHES else c["branch"]
        first = c["message"].strip().split("\n")[0]
        title = (branch or repo) if first.startswith("Merge ") else first[:100] or branch or repo
        keys = sorted({k.upper() for k in BRANCH_KEY.findall(branch)} |
                      {k for k in TITLE_KEY.findall(c["message"]) if k.split("-")[0] in prefixes})
        ukey, uname = unit_of(keys, repo, branch, None, title)
        unit(ukey, uname, title, profile, at, keys)
        rid = node(f"repo:{repo}", repo, "repo", profile, kind_label="저장소", repo=repo)
        if branch:
            src = node(f"branch:{repo}:{branch}", branch, "tool", profile, kind_label="브랜치", repo=repo)
        else:
            src = ticket(keys[0], profile) if keys else rid
        touch(src, at, ukey, text=title, url=c["url"], branch=c["branch"])
        edge(src, rid)
        for k in keys:
            edge(src, ticket(k, profile, repo=repo, unit=ukey))
        feed(at, "commit", title, src, branch or repo, profile)

    # Tickets assigned to me: in progress, or updated in the last 7 days.
    for key, t in mine.items():
        at = epoch(t.get("updated", ""))
        if now - at > window:
            continue
        ukey, uname = jira.unit_of(key)
        unit(ukey, uname, jira.name(key), PROFILE_WORK, at, [key])
        tid = touch(ticket(key, PROFILE_WORK), at, ukey)
        feed(at, "jira", f"{key} {t.get('status', '')}", tid, jira.name(key), PROFILE_WORK)

    # Notion pages edited recently. A Jira key in the title puts the page in that ticket's unit.
    for p in pages:
        at = epoch(p["at"])
        if now - at > window:
            continue
        keys = [k for k in TITLE_KEY.findall(p["title"]) if k.split("-")[0] in prefixes]
        ukey, uname = unit_of(keys, "", "", (f"notion:{p['id']}", p["title"]), p["title"])
        unit(ukey, uname, p["title"], PROFILE_WORK, at, keys)
        pid = touch(node(f"notion:{p['id']}", p["title"], "dailyNote", PROFILE_WORK, kind_label="Notion 페이지",
                         text=p["title"], url=p["url"]), at, ukey)
        for k in keys:
            edge(pid, ticket(k, PROFILE_WORK, unit=ukey))
        feed(at, "notion", p["title"], pid, p["title"], PROFILE_WORK)

    # My PRs waiting on review. A PR a session already linked keeps its unit and gains the role.
    received = []  # the latest review from each reviewer on my PRs, for the side panel
    for pr in (github.sent_reviews() if "github" in SOURCES else []):
        if now - epoch(pr["updatedAt"]) > window:
            continue
        repo = pr["repository"]["name"]
        me = (pr.get("author") or {}).get("login", "")
        for r in pr["latestReviews"]["nodes"]:
            who = (r.get("author") or {}).get("login", "")
            if who and who != me and now - epoch(r.get("submittedAt") or "") <= window:
                received.append({"pr": f"pr:{pr['url']}", "author": who, "state": r["state"], "at": r["submittedAt"],
                                 "text": github.plain(r.get("body"))[:300]})
        state = github.review_state(pr)
        reviewers = [r["requestedReviewer"].get("login") or r["requestedReviewer"].get("name", "")
                     for r in pr["reviewRequests"]["nodes"] if r.get("requestedReviewer")]
        reviewed = [f"{r['author']['login']}:{r['state']}" for r in pr["latestReviews"]["nodes"] if r.get("author")]
        pid = node(f"pr:{pr['url']}", f"{repo} #{pr['number']}", "source", PROFILE_WORK,
                   {"승인됨": 0.55, "수정 요청": 0.6}.get(state, 0.25), ("sent",), kind_label="보낸 리뷰",
                   text=pr["title"], url=pr["url"], review_state=state, reviewers=", ".join(reviewers),
                   reviewed=", ".join(reviewed), updated=pr["updatedAt"], repo=repo)
        edge(pid, node(f"repo:{repo}", repo, "repo", PROFILE_WORK, kind_label="저장소", repo=repo))
        if "unit" not in nodes[pid]["detail"]:
            keys = TITLE_KEY.findall(pr["title"])
            nodes[pid]["detail"]["unit"] = next((jira.unit_of(k)[0] for k in keys if jira.unit_of(k)[0] in units), "sent")

    # Obsidian notes edited recently (docs/design/obsidian-source.md). They come after every other source, so a
    # PR or ticket node that exists already only gains an edge and keeps its kind, profile, details and unit.
    by_name: dict[tuple[str, str], list[str]] = {}  # (vault, lowercased title) -> notes, for [[links]]
    by_tag: dict[tuple[str, str], list[tuple[str, str, str]]] = {}  # (vault, tag) -> (note, unit, profile)
    for n in notes:
        nid, title, profile = f"obsidian:{n['vault']}:{n['rel']}", n["title"], n["profile"]
        # A key in the title puts the note in that ticket's unit, like a Notion page. A key in the body only
        # links: a colleague's ticket in my meeting notes is not my work.
        tkeys = [k for k in TITLE_KEY.findall(title) if k.split("-")[0] in prefixes]
        bkeys = [k for k in n["keys"] if k.split("-")[0] in prefixes and k not in tkeys][:obsidian.PER_NOTE]
        ukey, uname = unit_of(tkeys, "", "", (nid, title), title)
        ukey = moved.get(ukey, ukey)
        unit(ukey, uname, title, PROFILE_WORK if tkeys else profile, n["at"], tkeys)
        for sid in edited.get(nid, []):
            edge(nid, sid)
        # A fresh note no session edited in the last hour was edited by hand: my activity, like a prompt.
        # ponytail: a session edit in the last FILES_SEC claims the note, even if I edited it after that.
        by_hand = now - n["at"] < LIVE_FILE_SEC and nid not in edited
        touch(node(nid, title, "dailyNote", profile, kind_label="Obsidian 노트", text=title, url=n["url"]),
              n["at"], ukey, source=by_hand)
        for k in tkeys + bkeys:
            if f"jira:{k}" not in nodes:
                # A ticket only the body names is drawn with the note but marked a mention, so that its Jira
                # status does not set the column and tags of the note's card (board.py).
                ticket(k, PROFILE_WORK, unit=ukey, **({} if k in tkeys else {"mention": True}))
            elif k in tkeys:
                # A ticket a review request's title made has no unit yet, and one an earlier note only mentioned
                # sits in that note's unit: either way it belongs to the unit its key names.
                d = nodes[f"jira:{k}"]["detail"]
                if d.pop("mention", False) or "unit" not in d:
                    d["unit"] = ukey
            edge(nid, f"jira:{k}")
        for url, repo, num in n["prs"]:
            if f"pr:{url}" not in nodes:
                node(f"pr:{url}", f"{repo} #{num}", "source", profile, kind_label="PR", url=url, repo=repo, unit=ukey)
            edge(nid, f"pr:{url}")
        by_name.setdefault((n["vault"], obsidian.fold(title)), []).append(nid)
        for t in n["tags"]:
            by_tag.setdefault((n["vault"], t), []).append((nid, ukey, profile))
        feed(n["at"], "obsidian", title, nid, title, profile)
    for n in notes:
        for target in n["links"]:
            for other in by_name.get((n["vault"], target), []):
                edge(f"obsidian:{n['vault']}:{n['rel']}", other)
    for (vault, t), members in by_tag.items():
        if len(members) > 1:  # a tag only one note carries says nothing about how notes relate
            tid = node(f"obsidian-tag:{vault}:{t}", f"#{t}", "concept", members[0][2], kind_label="Obsidian 태그",
                       unit=members[0][1])
            for nid, _, _ in members:
                edge(nid, tid)

    # A repository that is not itself a unit, and any node left without a unit, go to "common";
    # review requests join the unit of their ticket.
    for n in nodes.values():
        if n["kind"] == "repo" and "unit" not in n["detail"]:
            n["detail"]["unit"] = n["id"] if n["id"] in units else "common"
        if "review" in n["roles"]:
            keys = TITLE_KEY.findall(n["detail"].get("text", ""))
            n["detail"]["unit"] = next((jira.unit_of(k)[0] for k in keys if jira.unit_of(k)[0] in units), "review")
        n["detail"].setdefault("unit", "common")
    if any(n["detail"]["unit"] == "review" for n in nodes.values()):
        units["review"] = {"id": "review", "name": "리뷰 요청", "title": "나에게 온 리뷰 요청", "profile": PROFILE_WORK,
                           "keys": [], "updated": int(now), "glow": 0.5, "sessions": 0, "working": False}
    if any(n["detail"]["unit"] == "sent" for n in nodes.values()):
        units["sent"] = {"id": "sent", "name": "보낸 리뷰", "title": "내가 올리고 리뷰를 기다리는 PR",
                         "profile": PROFILE_WORK, "keys": [], "updated": int(now), "glow": 0.3, "sessions": 0,
                         "working": False}
    for u in units.values():
        u["count"] = sum(1 for n in nodes.values() if n["detail"]["unit"] == u["id"])

    activity.sort(key=lambda a: a["at"], reverse=True)
    # A handed-off PR's session links to its PR even when no source drew that PR any more.
    # Removed in place: mark_live's result depends on the set's iteration order, which a rebuilt set changes.
    edges.difference_update([(a, b) for a, b in edges if a not in nodes or b not in nodes])
    focus_level = model.think(now, nodes, edges)
    # Background: my tickets still in progress that lost the competition for the workspace.
    ws_units = {n["detail"]["unit"] for n in nodes.values() if "focus" in n["roles"]}
    for key, t in (mine.items() if not SESSIONS else ()):
        n = nodes.get(f"jira:{key}")  # absent when the ticket is older than the selected period
        if n and t.get("status", "").lower() not in JIRA_TODO | JIRA_DONE and n["detail"]["unit"] not in ws_units:
            n["roles"].append("running")
    # A note a session edited that changed in the last LIVE_FILE_SEC shines with that session: focused or in the
    # background. The note's own time counts, not the logged tool call, which a permission prompt can delay.
    for nid, sids in edited.items():
        if now - nodes[nid]["detail"]["at"] < LIVE_FILE_SEC:
            for sid in sids:
                roles = [r for r in ("focus", "running") if r in nodes[sid]["roles"] and r not in nodes[nid]["roles"]]
                nodes[nid]["roles"] += roles
                nodes[nid]["glow"] = max(nodes[nid]["glow"], 0.55 if nodes[nid]["roles"] else 0.0)
    model.mark_live(now, nodes, edges)

    # Names changed by hand: node names in names.json, unit names in the card file's title.
    names = load_names()
    for n in nodes.values():
        n["detail"]["auto_name"] = n["name"]
        n["name"] = names.get(n["id"], n["name"])
    for nid, sids in edited.items():
        nodes[nid]["detail"]["edited_by"] = "\n".join(dict.fromkeys(nodes[sid]["name"] for sid in sids))
    card_files = read_cards()
    for u in units.values():
        u["auto_name"] = u["name"]
        u["name"] = card_files.get(u["id"], {}).get("meta", {}).get("title") or names.get(u["id"], u["name"])

    ranked = sorted(units.values(), key=lambda u: (u["working"], u["glow"], u["updated"]), reverse=True)
    return {"schema": SCHEMA, "generated": int(now), "days": days, "focus_level": round(focus_level, 3), "handoff": HANDOFF,
            "units": ranked, "nodes": list(nodes.values()),
            "edges": [list(e) for e in sorted(edges) if e[0] in nodes and e[1] in nodes], "activity": activity[:40],
            "received": sorted(received, key=lambda r: r["at"], reverse=True)[:30],
            "board": board.build_board(units, nodes, names, card_files), "hosts": remote.status()}
