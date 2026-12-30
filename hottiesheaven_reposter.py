
import os
import re
from datetime import datetime, timezone, timedelta

from atproto import Client

# ============================================================
# HOTTIESHEAVEN REPOSTER
#
# - Maximum 3 Bluesky lists
# - Photos and videos only
# - Original posts and replies allowed
# - Reply author must be a member of the list
# - No quote posts
# - Lookback: 6 hours
# - Maximum 5 posts per user
# - Maximum 25 reposts per run
# ============================================================

HANDLE = "hottiesheaven.bsky.social"
PASSWORD = os.getenv("HOTTIESHEAVEN_PASSWORD")

REPOST_LISTS = [
    "https://bsky.app/profile/did:plc:huhmqdisujyzfrjlgmxgmol5/lists/3n2dywccj442j",
    "",  # Tweede lijst
    "",  # Derde lijst
]

LOOKBACK_HOURS = 6
MAX_PER_USER = 5
MAX_PER_RUN = 25
PAGE_SIZE = 100
MAX_PAGES = 30

STATE_FILE = "hottiesheaven_reposter_state.txt"


def log(message):
    print(f"[HottiesHeaven] {message}", flush=True)


def list_url_to_uri(url):
    match = re.search(
        r"profile/([^/]+)/lists/([^/?]+)",
        url.strip()
    )

    if not match:
        raise ValueError(f"Invalid Bluesky list URL: {url}")

    did, rkey = match.groups()
    return f"at://{did}/app.bsky.graph.list/{rkey}"


def get_list_members(client, list_uri):
    members = set()
    cursor = None

    while True:
        params = {
            "list": list_uri,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.graph.get_list(params)

        for item in response.items:
            members.add(item.subject.did)

        cursor = response.cursor

        if not cursor:
            break

    return members


def get_media_type(post):
    embed = getattr(post, "embed", None)

    if embed is None:
        return None

    # Accept direct image and video embeds.
    # Record-with-media and quote embeds are excluded.
    type_name = type(embed).__name__

    if "RecordWithMedia" in type_name:
        return None

    if "ImagesView" in type_name:
        if getattr(embed, "images", None):
            return "photo"

    if "VideoView" in type_name:
        if getattr(embed, "playlist", None):
            return "video"

    return None


def is_quote_post(post):
    record = getattr(post, "record", None)
    embed = getattr(record, "embed", None)

    if embed is None:
        return False

    return "Record" in type(embed).__name__


def parse_created_at(value):
    if not value:
        return None

    try:
        result = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except (ValueError, AttributeError):
        return None


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return set(
                line.strip()
                for line in file
                if line.strip()
            )
    except FileNotFoundError:
        return set()


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        for uri in sorted(state):
            file.write(uri + "\n")


def get_list_posts(client, list_uri, members, cutoff):
    posts = []
    cursor = None
    checked = 0

    stats = {
        "old": 0,
        "no_date": 0,
        "not_member": 0,
        "no_media": 0,
        "quote": 0,
        "eligible": 0,
    }

    for page in range(MAX_PAGES):

        params = {
            "list": list_uri,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(params)

        if not response.feed:
            break

        for item in response.feed:
            checked += 1
            post = item.post

            record = getattr(post, "record", None)

            created_at = parse_created_at(
                getattr(record, "created_at", None)
            )

            if not created_at:
                stats["no_date"] += 1
                continue

            if created_at < cutoff:
                stats["old"] += 1
                continue

            author_did = post.author.did

            if author_did not in members:
                stats["not_member"] += 1
                continue

            if is_quote_post(post):
                stats["quote"] += 1
                continue

            media_type = get_media_type(post)

            if not media_type:
                stats["no_media"] += 1
                continue

            posts.append({
                "uri": post.uri,
                "cid": post.cid,
                "author": author_did,
                "created_at": created_at,
                "media": media_type,
            })

            stats["eligible"] += 1

        cursor = response.cursor

        if not cursor:
            break

    log(
        f"Feed checked: {checked} | "
        f"Old: {stats['old']} | "
        f"No date: {stats['no_date']} | "
        f"Not member: {stats['not_member']} | "
        f"No media: {stats['no_media']} | "
        f"Quotes: {stats['quote']} | "
        f"Eligible: {stats['eligible']}"
    )

    return posts


def main():
    if not PASSWORD:
        raise RuntimeError(
            "Missing GitHub Secret HOTTIESHEAVEN_PASSWORD."
        )

    urls = [
        url.strip()
        for url in REPOST_LISTS
        if url.strip()
    ]

    if not urls:
        raise RuntimeError("No repost lists configured.")

    if len(urls) > 3:
        raise RuntimeError("Maximum 3 lists allowed.")

    client = Client()
    client.login(HANDLE, PASSWORD)

    log(f"Logged in as {HANDLE}.")

    cutoff = datetime.now(timezone.utc) - timedelta(
        hours=LOOKBACK_HOURS
    )

    state = load_state()
    all_posts = []
    seen = set()

    for url in urls:
        list_uri = list_url_to_uri(url)

        log(f"Reading list: {list_uri}")

        members = get_list_members(client, list_uri)

        log(f"List members found: {len(members)}")

        posts = get_list_posts(
            client,
            list_uri,
            members,
            cutoff
        )

        for post in posts:
            if post["uri"] not in seen:
                seen.add(post["uri"])
                all_posts.append(post)

    all_posts.sort(
        key=lambda post: post["created_at"],
        reverse=True
    )

    log(f"Total unique eligible posts: {len(all_posts)}")

    user_counts = {}
    reposted = 0
    skipped_state = 0
    skipped_limit = 0

    for post in all_posts:

        if reposted >= MAX_PER_RUN:
            break

        author = post["author"]

        if post["uri"] in state:
            skipped_state += 1
            continue

        if user_counts.get(author, 0) >= MAX_PER_USER:
            skipped_limit += 1
            continue

        try:
            client.repost(post["uri"], post["cid"])

            state.add(post["uri"])
            user_counts[author] = user_counts.get(author, 0) + 1
            reposted += 1

            log(
                f"Reposted {post['media']} | "
                f"Author: {author} | "
                f"Total: {reposted}/{MAX_PER_RUN}"
            )

        except Exception as exc:
            log(f"Repost skipped: {exc}")

    save_state(state)

    log("================================")
    log(f"Eligible posts found: {len(all_posts)}")
    log(f"Already in state: {skipped_state}")
    log(f"Skipped per-user limit: {skipped_limit}")
    log(f"Successful reposts: {reposted}")
    log("HOTTIESHEAVEN REPOSTER COMPLETE")
    log("================================")


if __name__ == "__main__":
    main()
