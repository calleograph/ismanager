"""Who may read transcripts made from watched folders: administrators and the directory groups of each rule."""
import json

from . import directory


def group_lines(text):
    return list(dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()))


def rules(db, person):
    """Transcription rules whose results this signed-in person may open."""
    if person is None:
        return []
    found = db.execute("SELECT id,name,viewer_groups FROM watch_rules WHERE kind='transcription' ORDER BY name,id").fetchall()
    if person["admin"]:
        return found
    groups = json.loads(person["groups"])
    # group_allowed treats an empty list as «everyone», here it means administrators only.
    return [rule for rule in found
            if (allowed := group_lines(rule["viewer_groups"])) and directory.group_allowed(groups, allowed)]


def is_viewer(db, groups):
    return bool(rules(db, {"admin": 0, "groups": json.dumps(groups)}))


def shared(db):
    """Whether any folder is opened to a directory group, so it makes sense to offer a sign-in."""
    return db.execute("SELECT 1 FROM watch_rules WHERE kind='transcription' AND viewer_groups!='' LIMIT 1").fetchone() is not None
