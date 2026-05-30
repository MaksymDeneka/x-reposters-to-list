"""Offline checks for the network-free logic: parsing, ranking, CSV round-trip.

Users are plain dicts (the shape xclient returns), matching main.py's API.

Run:  .venv/Scripts/python.exe test_offline.py
"""
import csv
import os

import main
import xclient


def mk(i, f):
    return {"id": str(i), "screen_name": f"user{i}", "name": f"User {i}",
            "followers_count": f, "following_count": 10, "statuses_count": 5,
            "listed_count": 1, "verified": False, "is_blue_verified": f > 500}


def gql_user(uid, handle, followers):
    """A GraphQL `user_results` node as X actually nests it."""
    return {"user_results": {"result": {
        "__typename": "User", "rest_id": str(uid),
        "is_blue_verified": False,
        "legacy": {"screen_name": handle, "name": handle,
                   "followers_count": followers, "friends_count": 1,
                   "statuses_count": 1, "listed_count": 0},
    }}}


def timeline(users, bottom_cursor):
    """A minimal timeline-shaped response with N users + a Bottom cursor."""
    entries = [{"content": {"itemContent": u}} for u in users]
    entries.append({"entryId": "cursor-bottom-X",
                    "content": {"cursorType": "Bottom", "value": bottom_cursor}})
    return {"data": {"x": {"timeline": {"instructions":
            [{"type": "TimelineAddEntries", "entries": entries}]}}}}


def test_parse_users_and_cursor_from_graphql_shape():
    """_extract_users digs users out of nested user_results.result, with followers."""
    resp = timeline([gql_user(1, "alice", 500), gql_user(2, "bob", 9000)], "CURSOR_2")
    users = xclient._extract_users(resp)
    assert {u["id"] for u in users} == {"1", "2"}
    assert {u["screen_name"] for u in users} == {"alice", "bob"}
    assert dict((u["id"], u["followers_count"]) for u in users) == {"1": 500, "2": 9000}
    assert xclient._extract_bottom_cursor(resp) == "CURSOR_2"


def test_bottom_cursor_absent_returns_none():
    """No Bottom cursor -> None (so pagination knows to stop), even with users present.

    Regression guard: an early version had a stray `return None` inside the loop
    that made this function return after the first node every time.
    """
    resp = {"data": {"timeline": {"instructions": [{"entries": [
        {"content": {"itemContent": gql_user(7, "carol", 10)}},
    ]}]}}}
    assert xclient._extract_bottom_cursor(resp) is None
    assert len(xclient._extract_users(resp)) == 1  # user still found despite no cursor


def test_extract_tweet_id():
    assert main.extract_tweet_id("https://x.com/jack/status/20?s=1") == "20"
    assert main.extract_tweet_id("https://twitter.com/a/status/123456") == "123456"
    assert main.extract_tweet_id("987654321") == "987654321"


def test_sort_and_csv_roundtrip():
    users = [mk(1, 50), mk(2, 9000), mk(3, 300), mk(4, 1500), mk(5, 700)]
    ranked = sorted(users, key=lambda u: u["followers_count"], reverse=True)
    assert [u["id"] for u in ranked] == ["2", "4", "5", "3", "1"]

    path = os.path.join("output", "_selftest.csv")
    main.write_csv(path, ranked, select_count=3)

    # 'selected' column present + rows marked -> only the 3 marked rows return
    members = main.read_csv_members(path)
    assert members == [("2", "user2"), ("4", "user4"), ("5", "user5")], members

    # no rows marked -> all rows return
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
    for r in rows:
        r["selected"] = ""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=main.CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    assert len(main.read_csv_members(path)) == 5

    os.remove(path)


def test_csv_handle_normalization():
    """Hand-written CSV with @-prefixed handles and no user_id should still parse."""
    path = os.path.join("output", "_selftest_handles.csv")
    os.makedirs("output", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["screen_name", "user_id"])
        w.writerow(["@alice", ""])
        w.writerow(["bob", ""])
    assert main.read_csv_members(path) == [("", "alice"), ("", "bob")]
    os.remove(path)


def test_parse_tweet_ref():
    assert main.parse_tweet_ref("https://x.com/jack/status/20?s=1") == ("20", "jack")
    assert main.parse_tweet_ref("https://twitter.com/a/status/123") == ("123", "a")
    assert main.parse_tweet_ref("987") == ("987", None)
    assert main.parse_tweet_ref("not-a-tweet") == (None, None)


def test_read_targets_utf16_empty_and_dedup():
    """Targets file: UTF-16 (BOM) parses; duplicates collapse; empty -> []."""
    path = os.path.join("output", "_targets.txt")
    os.makedirs("output", exist_ok=True)

    body = ("https://x.com/a/status/111\n"
            "https://x.com/b/status/222\n"
            "https://x.com/a/status/111\n")  # dup -> collapses
    with open(path, "wb") as f:
        f.write(body.encode("utf-16"))  # UTF-16 BOM (what Windows editors emit)
    assert main.read_targets(path) == [
        "https://x.com/a/status/111", "https://x.com/b/status/222"]

    # empty file -> no targets (the real-world incident: a 0-byte file)
    open(path, "wb").close()
    assert main.read_targets(path) == []

    os.remove(path)


if __name__ == "__main__":
    test_extract_tweet_id()
    print("OK  extract_tweet_id")
    test_sort_and_csv_roundtrip()
    print("OK  sort + CSV round-trip + 'selected' curation filter")
    test_csv_handle_normalization()
    print("OK  handle normalization (@ stripped, missing id tolerated)")
    test_parse_users_and_cursor_from_graphql_shape()
    print("OK  parse users + bottom cursor from GraphQL timeline shape")
    test_bottom_cursor_absent_returns_none()
    print("OK  bottom-cursor-absent returns None (pagination stop signal)")
    test_parse_tweet_ref()
    print("OK  parse_tweet_ref (url/id -> tweet_id, handle)")
    test_read_targets_utf16_empty_and_dedup()
    print("OK  read_targets: UTF-16 BOM, de-dupe, empty-file -> []")
    print("ALL OFFLINE CHECKS PASSED")
