"""The daily digest's HTML alternative.

The digest is a report, not an alert: it covers a day, so it can be long, it
must still fit Gmail, and it must be readable when the answer is "nothing
happened". These tests are about those three, and about the parts of the email
that must not change — the plain text and the subject.
"""

import re

import pytest

from sonde.notify import digest as dg
from sonde.notify import email_html as h

IMG = b"\xff\xd8\xff\xd9"
COUNTED = {"tracked": 1234, "reported": 1400, "verified": 10, "mutuals": 5,
           "ignored": 2}


def person(did: str, *, verified_status: str = "none", **extra) -> dict:
    return {
        "did": did,
        "handle": f"{did.split(':')[-1]}.bsky.social",
        "display_name": f"Person {did[-1].upper()}",
        "followers_count": 100,
        "influence_score": 10.0,
        "verified_status": verified_status,
        "detected_at": "2026-11-27T09:00:00.000Z",
        **extra,
    }


def a_digest(**extra) -> dg.Digest:
    base = dict(counts=dict(COUNTED), last_sync_hours=1.5,
                since="2026-11-26T14:00:00+00:00")
    base.update(extra)
    return dg.Digest(**base)


def test_sections_carry_their_counts_and_the_people():
    d = a_digest(arrivals=[person("did:plc:a"), person("did:plc:b")],
                 returns=[person("did:plc:r")])
    html = dg.render_html(d)
    assert "NEW FOLLOWERS (2)" in html
    assert "RETURNED (1)" in html
    assert "Person A" in html


def test_a_person_with_a_picture_gets_a_cid_reference():
    d = a_digest(arrivals=[person("did:plc:a")])
    html = dg.render_html(d, images={"did:plc:a": IMG})
    assert f'src="cid:{h.cid_for("did:plc:a")}"' in html


def test_a_verified_person_gets_the_blue_check():
    d = a_digest(arrivals=[person("did:plc:a", verified_status="valid")])
    assert f"cid:{h.CHECK_CID}" in dg.render_html(d)


def test_verified_badges_in_post_cards_stay_small_without_image_attributes():
    d = a_digest(notable_interactions=[
        person("did:plc:a", verified_status="valid", kind="like",
               subject="at://did:plc:me/app.bsky.feed.post/x",
               occurred_at="2026-11-27T09:00:00.000Z"),
    ])
    html = dg.build_message(d).get_body(("html",)).get_content()
    badge = re.search(r'<img src="cid:check@sonde"[^>]*>', html).group()
    style = re.search(r' style="([^"]*)"', badge).group(1)
    properties = dict(rule.split(":", 1) for rule in style.split(";") if rule)
    assert (properties.get("width"), properties.get("height")) == ("14px", "14px")


def test_problems_come_first_and_cannot_inject_markup():
    d = a_digest(problems=["A sweep failed: <script>alert(1)</script>"],
                 arrivals=[person("did:plc:a")])
    html = dg.render_html(d)
    assert "<script" not in html
    assert "&lt;script&gt;" in html
    assert html.index("NEEDS ATTENTION") < html.index("NEW FOLLOWERS")


def test_a_quiet_day_still_shows_the_totals():
    html = dg.render_html(a_digest())
    assert "No follower changes in the last 24 hours." in html
    assert "1,234" in html and "verified" in html


def test_the_gap_between_tracked_and_reported_is_stated():
    html = dg.render_html(a_digest())
    assert "1,400 reported" in html and "permanent" in html


def test_every_image_is_a_cid_reference():
    d = a_digest(arrivals=[person("did:plc:a", verified_status="valid")])
    html = dg.render_html(d, images={"did:plc:a": IMG})
    for tag in html.split("<img")[1:]:
        assert tag.split(">")[0].count('src="cid:') == 1


def test_the_message_attaches_every_avatar_it_refers_to():
    d = a_digest(arrivals=[person("did:plc:a"), person("did:plc:b")])
    images = {"did:plc:a": IMG, "did:plc:b": IMG}
    message = dg.build_message(d, images)
    html = message.get_body(("html",)).get_content()
    parts = {p["Content-ID"].strip("<>") for p in message.walk()
             if p.get_content_type() == "image/jpeg"}
    assert parts == {h.cid_for("did:plc:a"), h.cid_for("did:plc:b")}
    for cid in parts:
        assert f"cid:{cid}" in html


def test_the_plain_text_part_and_subject_are_unchanged():
    d = a_digest(arrivals=[person("did:plc:a")])
    message = dg.build_message(d)
    assert (message.get_body(("plain",)).get_content().rstrip("\n")
            == dg.render_text(d))
    assert message["Subject"] == d.subject


def test_a_very_busy_day_stays_under_gmails_clip():
    """Twenty-five per section, a day of likes, and a picture for twelve."""
    people = [person(f"did:plc:{i:02d}") for i in range(25)]
    likes = [{**person(f"did:plc:l{i:02d}"), "kind": "like",
              "subject": "at://did:plc:me/app.bsky.feed.post/x",
              "occurred_at": "2026-11-27T09:00:00.000Z"} for i in range(25)]
    d = a_digest(arrivals=people, returns=people, renames=people,
                 notable_interactions=likes,
                 previews={"at://did:plc:me/app.bsky.feed.post/x": "A post"})
    # `send` fetches through avatars(), which stops at twelve; twelve is what
    # the renderer can therefore ever refer to.
    images = {p["did"]: IMG for p in people[:12]}
    html = dg.render_html(d, images=images)
    # 92 KB measured on 2026-11-27: inside the clip, with room for one section
    # to grow before anything is lost (the plain part is complete regardless).
    assert len(html.encode()) < 102_000
    assert len([1 for p in dg.build_message(d, images).walk()
                if p.get_content_type() == "image/jpeg"]) == 12
