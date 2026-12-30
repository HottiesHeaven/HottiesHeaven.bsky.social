
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from atproto import Client

# ============================================================
# HOTTIESHEAVEN REPOSTER
# Account: hottiesheaven.bsky.social
#
# - Originele foto- en videoposts reposten
# - Replies toegestaan als auteur lid is van de repostlijst
# - Quote posts nooit reposten
# - Alleen posts uit de laatste 6 uur
# - Maximaal 5 posts per gebruiker
# - Maximaal 25 reposts per run
# - Like na succesvolle nieuwe repost
# - Nooit automatisch unliken
# - Repost- en like-status samen bewaren
# ============================================================

USERNAME = "hottiesheaven.bsky.social"
PASSWORD = os.getenv("HOTTIESHEAVEN_PASSWORD")

REPOST_LISTS = [
    "https://bsky.app/profile/did:plc:huhmqdisujyzfrjlgmxgmol5/lists/3n2dywccj442j",
    "",
    "",
]

LOOKBACK_HOURS = 6
MAX_PER_USER = 5
MAX_PER_RUN = 25
PAGE_SIZE = 100
MAX_PAGES = 30
SLEEP_SECONDS = 2

STATE_FILE = "hottiesheaven_reposter_state.txt"


def log(message):
    print(f"[HottiesHeaven] {message}", flush=True)


def now_utc():
    return datetime.now(timezone.utc)


def parse_datetime(value):
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, AttributeError, TypeError):
        return None


def get_attr(obj, name):
    return getattr(obj, name, None) if obj is not None else None


def list_url_to_uri(url):
    match = re.search(
        r"profile/([^/]+)/lists/([^/?]+)",
        url.strip()
    )

    if not match:
        raise ValueError(f"Ongeldige Bluesky lijst-URL: {url}")

    owner, rkey = match.groups()

    if owner.startswith("did:"):
        did = owner
    else:
        did = client.resolve_handle(owner).did

    return f"at://{did}/app.bsky.graph.list/{rkey}"


def load_state():
    state = {
        "reposts": set(),
        "likes": set(),
    }

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            for line in file:
                line = line.strip()

                if not line:
                    continue

                # Nieuwe state-regels.
                if line.startswith("REPOST|"):
                    state["reposts"].add(line[7:])
                elif line.startswith("LIKE|"):
                    state["likes"].add(line[5:])

                # Compatibiliteit met het oude statebestand:
                # bestaande regels bevatten alleen de post-URI.
                elif line.startswith("at://"):
                    state["reposts"].add(line)

    except FileNotFoundError:
        pass

    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        for uri in sorted(state["reposts"]):
            file.write(f"REPOST|{uri}\n")

        for uri in sorted(state["likes"]):
            file.write(f"LIKE|{uri}\n")


def get_list_members(list_uri):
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


def post_datetime(post):
    record = get_attr(post, "record")
    created_at = get_attr(record, "created_at")

    dt = parse_datetime(created_at)

    if not dt:
        dt = parse_datetime(get_attr(post, "indexed_at"))

    return dt


def is_reply(post):
    record = get_attr(post, "record")
    return get_attr(record, "reply") is not None


def embed_type(post):
    """
    Controleert record-embed en view-embed.
    Quote posts worden altijd uitgesloten.
    """

    record = get_attr(post, "record")

    embeds = [
        get_attr(record, "embed"),
        get_attr(post, "embed"),
    ]

    # Eerst quote embeds uitsluiten.
    for embed in embeds:
        if embed is None:
            continue

        name = embed.__class__.__name__.lower()
        py_type = str(
            getattr(embed, "py_type", "") or ""
        ).lower()

        type_text = name + " " + py_type

        if (
            "recordwithmedia" in type_text
            or "record_with_media" in type_text
            or "record" in type_text
        ):
            return "quote"

    # Directe foto- en video-embeds herkennen.
    for embed in embeds:
        if embed is None:
            continue

        name = embed.__class__.__name__.lower()
        py_type = str(
            getattr(embed, "py_type", "") or ""
        ).lower()

        type_text = name + " " + py_type

        if "images" in type_text:
            return "photo"

        if "video" in type_text:
            return "video"

    return "none"


def suitable(post):
    return embed_type(post) in {"photo", "video"}


def get_list_posts(list_uri, members, cutoff):
    posts = []
    cursor = None

    stats = {
        "checked": 0,
        "old": 0,
        "no_date": 0,
        "not_member": 0,
        "no_media": 0,
        "quotes": 0,
        "eligible": 0,
        "replies": 0,
    }

    for page in range(1, MAX_PAGES + 1):
        params = {
            "list": list_uri,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(params)

        if not response.feed:
            break

        stop_scanning = False

        for item in response.feed:
            post = item.post
            stats["checked"] += 1

            # Auteur moet lid zijn van de ingestelde lijst.
            if post.author.did not in members:
                stats["not_member"] += 1
                continue

            created_at = post_datetime(post)

            if not created_at:
                stats["no_date"] += 1
                continue

            if created_at < cutoff:
                stats["old"] += 1
                stop_scanning = True
                continue

            media = embed_type(post)

            if media == "quote":
                stats["quotes"] += 1
                continue

            if media not in {"photo", "video"}:
                stats["no_media"] += 1
                continue

            reply = is_reply(post)

            if reply:
                stats["replies"] += 1

            posts.append({
                "uri": post.uri,
                "cid": post.cid,
                "author": post.author.did,
                "created_at": created_at,
                "media": media,
                "reply": reply,
            })

            stats["eligible"] += 1

        log(f"Pagina {page}: {len(response.feed)} posts bekeken")

        if stop_scanning or not response.cursor:
            break

        cursor = response.cursor

    log(
        "Feedcontrole: "
        f"{stats['checked']} bekeken | "
        f"Oud: {stats['old']} | "
        f"Geen datum: {stats['no_date']} | "
        f"Geen lid: {stats['not_member']} | "
        f"Geen media: {stats['no_media']} | "
        f"Quotes: {stats['quotes']} | "
        f"Replies: {stats['replies']} | "
        f"Geschikt: {stats['eligible']}"
    )

    return posts


def like_post(uri, cid, state):
    """
    Like uitsluitend na een succesvolle nieuwe repost.
    Nooit unliken.
    """

    if uri in state["likes"]:
        log(f"LIKE SKIP: al geregistreerd | {uri}")
        return

    try:
        client.like(uri, cid)

        state["likes"].add(uri)

        log(f"LIKE SUCCESS | {uri}")

        time.sleep(0.5)

    except Exception as exc:
        message = str(exc).lower()

        # Als Bluesky meldt dat de post al geliket is,
        # registreren we dit zonder een unlike uit te voeren.
        if "already" in message or "duplicate" in message:
            state["likes"].add(uri)
            log(f"LIKE BESTOND AL | {uri}")
        else:
            log(f"LIKE ERROR | {uri}: {exc}")


def main():
    if not PASSWORD:
        raise RuntimeError(
            "GitHub Secret HOTTIESHEAVEN_PASSWORD ontbreekt."
        )

    urls = [
        url.strip()
        for url in REPOST_LISTS
        if url.strip()
    ]

    if not urls:
        raise RuntimeError("Geen repostlijst ingesteld.")

    if len(urls) > 3:
        raise RuntimeError("Maximaal 3 repostlijsten toegestaan.")

    global client

    client = Client()
    client.login(USERNAME, PASSWORD)

    log(f"Ingelogd als {USERNAME}")

    cutoff = now_utc() - timedelta(hours=LOOKBACK_HOURS)
    state = load_state()

    all_posts = []
    seen = set()

    for url in urls:
        list_uri = list_url_to_uri(url)

        log(f"Lijst ophalen: {list_uri}")

        members = get_list_members(list_uri)

        log(f"Leden gevonden: {len(members)}")

        posts = get_list_posts(
            list_uri,
            members,
            cutoff
        )

        for post in posts:
            if post["uri"] not in seen:
                seen.add(post["uri"])
                all_posts.append(post)

    # Oudste eerst.
    all_posts.sort(
        key=lambda post: post["created_at"]
    )

    user_counts = defaultdict(int)

    reposted = 0
    liked = 0
    already_done = 0
    skipped_user_limit = 0

    log(f"Totaal geschikte unieke posts: {len(all_posts)}")

    for post in all_posts:
        if reposted >= MAX_PER_RUN:
            log("Maximum aantal reposts bereikt.")
            break

        uri = post["uri"]
        cid = post["cid"]
        author = post["author"]

        if uri in state["reposts"]:
            already_done += 1
            continue

        if user_counts[author] >= MAX_PER_USER:
            skipped_user_limit += 1
            continue

        try:
            # Originele post rechtstreeks reposten.
            client.repost(uri, cid)

            state["reposts"].add(uri)
            user_counts[author] += 1
            reposted += 1

            post_type = "REPLY" if post["reply"] else "POST"

            log(
                f"REPOST {post['media']} [{post_type}] | "
                f"Auteur: {author} | "
                f"{reposted}/{MAX_PER_RUN} | {uri}"
            )

            # Like direct na succesvolle repost.
            likes_before = len(state["likes"])

            like_post(uri, cid, state)

            if len(state["likes"]) > likes_before:
                liked += 1

            # State direct bewaren, zodat repost en like-status
            # niet verloren gaan als een volgende actie mislukt.
            save_state(state)

            time.sleep(SLEEP_SECONDS)

        except Exception as exc:
            message = str(exc).lower()

            if "already" in message or "duplicate" in message:
                state["reposts"].add(uri)
                log(f"REPOST BESTOND AL | {uri}")
            else:
                log(f"REPOST ERROR | {uri}: {exc}")

            save_state(state)

    save_state(state)

    log("================================")
    log(f"Geschikte posts gevonden: {len(all_posts)}")
    log(f"Al verwerkt: {already_done}")
    log(f"Overgeslagen per-user limiet: {skipped_user_limit}")
    log(f"Succesvolle reposts: {reposted}")
    log(f"Nieuwe likes geregistreerd: {liked}")
    log(f"Totaal reposts in state: {len(state['reposts'])}")
    log(f"Totaal likes in state: {len(state['likes'])}")
    log("HOTTIESHEAVEN REPOSTER COMPLETE")
    log("================================")


if __name__ == "__main__":
    main()
