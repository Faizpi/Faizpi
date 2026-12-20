import os
import re
import time
from datetime import date, datetime, timedelta, timezone
import requests
from lxml import etree

# --- CONFIGURATION ---
USERNAME = os.getenv("USER_NAME", "Faizpi")
TOKEN = os.getenv("ACCESS_TOKEN") or os.getenv("GITHUB_TOKEN")
BIRTH_DATE = date(2005, 3, 2)
WIB = timezone(timedelta(hours=7))
SVG_FILES = ("dark_mode.svg", "light_mode.svg")
LINE_WIDTH = 62

SESSION = requests.Session()
HEADERS = {"User-Agent": f"{USERNAME}-readme-sync"}
if TOKEN:
    HEADERS["Authorization"] = f"Bearer {TOKEN}"


def calculate_age(birthdate: date) -> str:
    today = datetime.now(WIB).date()
    years = today.year - birthdate.year
    months = today.month - birthdate.month
    days = today.day - birthdate.day

    if days < 0:
        months -= 1
        last_month_end = today.replace(day=1) - timedelta(days=1)
        days += last_month_end.day

    if months < 0:
        years -= 1
        months += 12

    return f"{years} years, {months} months, {days} days"


def make_dots(left_len: int, right_len: int, total: int = LINE_WIDTH) -> str:
    avail = total - (3 + left_len + 1 + right_len)
    if avail <= 2:
        return " "
    return " " + ("." * (avail - 2)) + " "


def split_dots(prefix_len: int, value_len: int, budget: int) -> str:
    avail = budget - prefix_len - value_len
    if avail <= 2:
        return " "
    return " " + ("." * (avail - 2)) + " "


def parse_existing_int(svg_path: str, element_id: str, default: int = 0) -> int:
    try:
        tree = etree.parse(svg_path)
        el = tree.xpath(f"//*[@id='{element_id}']")
        if el and el[0].text:
            digits = re.sub(r"[^\d]", "", el[0].text)
            if digits:
                return int(digits)
    except Exception:
        pass
    return default


def graphql_query(query: str, variables: dict) -> dict | None:
    if not TOKEN:
        return None
    try:
        resp = SESSION.post(
            "https://api.github.com/graphql",
            json={"query": query, "variables": variables},
            headers=HEADERS,
            timeout=20,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if "errors" not in payload and payload.get("data"):
                return payload["data"]
            print("GraphQL warning:", payload.get("errors"))
        else:
            print(f"GraphQL HTTP {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        print(f"GraphQL error: {exc}")
    return None


def fetch_graphql_profile(username: str) -> dict | None:
    query = """
    query($login: String!) {
      user(login: $login) {
        createdAt
        followers { totalCount }
        repositories(ownerAffiliations: OWNER, isFork: false, first: 100) {
          totalCount
          nodes {
            nameWithOwner
            stargazerCount
            isFork
            isPrivate
          }
          pageInfo { hasNextPage endCursor }
        }
        allRepos: repositories(ownerAffiliations: OWNER) {
          totalCount
        }
        repositoriesContributedTo(
          contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]
          includeUserRepositories: true
        ) {
          totalCount
        }
      }
    }
    """
    data = graphql_query(query, {"login": username})
    if not data or not data.get("user"):
        return None
    user = data["user"]

    # Fetch any extra pages of owned non-fork repos if > 100
    nodes = list(user["repositories"]["nodes"])
    page_info = user["repositories"]["pageInfo"]
    while page_info.get("hasNextPage"):
        page_q = """
        query($login: String!, $cursor: String!) {
          user(login: $login) {
            repositories(ownerAffiliations: OWNER, isFork: false, first: 100, after: $cursor) {
              nodes { nameWithOwner stargazerCount isFork isPrivate }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """
        pdata = graphql_query(page_q, {"login": username, "cursor": page_info["endCursor"]})
        if not pdata:
            break
        nodes.extend(pdata["user"]["repositories"]["nodes"])
        page_info = pdata["user"]["repositories"]["pageInfo"]

    # Sum commit contributions across every year since account creation
    created_year = int(user["createdAt"][:4])
    current_year = datetime.now(WIB).year
    total_commits = 0
    for yr in range(created_year, current_year + 1):
        yr_q = """
        query($login: String!, $from: DateTime!, $to: DateTime!) {
          user(login: $login) {
            contributionsCollection(from: $from, to: $to) {
              totalCommitContributions
              restrictedContributionsCount
            }
          }
        }
        """
        ydata = graphql_query(
            yr_q,
            {
                "login": username,
                "from": f"{yr}-01-01T00:00:00Z",
                "to": f"{yr}-12-31T23:59:59Z",
            },
        )
        if ydata and ydata.get("user"):
            cc = ydata["user"]["contributionsCollection"]
            total_commits += cc.get("totalCommitContributions", 0)
            total_commits += cc.get("restrictedContributionsCount", 0)

    stars = sum(n.get("stargazerCount", 0) for n in nodes)
    return {
        "followers": user["followers"]["totalCount"],
        "repos": user["allRepos"]["totalCount"],
        "contributed": user["repositoriesContributedTo"]["totalCount"],
        "stars": stars,
        "commits": total_commits,
        "owned_repo_names": [n["nameWithOwner"] for n in nodes],
    }


def fetch_rest_profile(username: str) -> dict:
    print("Using REST API fallback...")
    r_user = SESSION.get(
        f"https://api.github.com/users/{username}", headers=HEADERS, timeout=20
    ).json()
    followers = r_user.get("followers", 0)
    public_repos = r_user.get("public_repos", 0)

    repos = []
    page = 1
    while True:
        resp = SESSION.get(
            f"https://api.github.com/users/{username}/repos?per_page=100&page={page}",
            headers=HEADERS,
            timeout=20,
        )
        batch = resp.json()
        if not isinstance(batch, list) or not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    stars = sum(r.get("stargazers_count", 0) for r in repos)
    non_fork_names = [r["full_name"] for r in repos if not r.get("fork", False)]

    total_commits = 0
    for full_name in non_fork_names:
        for attempt in range(3):
            try:
                resp = SESSION.get(
                    f"https://api.github.com/repos/{full_name}/stats/contributors",
                    headers=HEADERS,
                    timeout=15,
                )
                if resp.status_code == 202:
                    time.sleep(1.5)
                    continue
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for contrib in data:
                            author = contrib.get("author") or {}
                            if author.get("login", "").lower() == username.lower():
                                total_commits += contrib.get("total", 0)
                                break
                break
            except Exception as exc:
                print(f"Commit error for {full_name}: {exc}")
                break

    return {
        "followers": followers,
        "repos": public_repos,
        "contributed": public_repos,
        "stars": stars,
        "commits": total_commits,
        "owned_repo_names": non_fork_names,
    }


def fetch_lines_of_code(repo_names: list[str]) -> tuple[int, int]:
    lines_added = 0
    lines_deleted = 0
    for full_name in repo_names:
        url = f"https://api.github.com/repos/{full_name}/stats/code_frequency"
        for attempt in range(4):
            try:
                resp = SESSION.get(url, headers=HEADERS, timeout=15)
                if resp.status_code == 202:
                    time.sleep(1.5)
                    continue
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for week in data:
                            if len(week) >= 3:
                                lines_added += int(week[1])
                                lines_deleted += abs(int(week[2]))
                break
            except Exception as exc:
                print(f"LOC error for {full_name}: {exc}")
                break
    return lines_added, lines_deleted


def update_svg(svg_path: str, stats: dict) -> None:
    parser = etree.XMLParser(remove_blank_text=False)
    tree = etree.parse(svg_path, parser)

    def set_text(tid: str, value: str) -> None:
        el = tree.xpath(f"//*[@id='{tid}']")
        if el:
            el[0].text = value

    age_str = stats["age"]
    repo_str = f"{stats['repos']:,}"
    contrib_str = f"{stats['contributed']:,}"
    star_str = f"{stats['stars']:,}"
    commit_str = f"{stats['commits']:,}"
    follower_str = f"{stats['followers']:,}"
    loc_total_str = f"{stats['loc_total']:,}"
    loc_add_str = f"{stats['loc_add']:,}"
    loc_del_str = f"{stats['loc_del']:,}"

    set_text("age_data", age_str)
    set_text("age_data_dots", make_dots(len("Uptime"), len(age_str)))

    set_text("repo_data", repo_str)
    set_text("contrib_data", contrib_str)
    set_text("repo_data_dots", split_dots(25 + len(contrib_str), len(repo_str), 36))

    set_text("star_data", star_str)
    set_text("star_data_dots", split_dots(6, len(star_str), 23))

    set_text("commit_data", commit_str)
    set_text("commit_data_dots", split_dots(11, len(commit_str), 36))

    set_text("follower_data", follower_str)
    set_text("follower_data_dots", split_dots(10, len(follower_str), 23))

    loc_right = f"{loc_total_str} ( {loc_add_str}++, {loc_del_str}-- )"
    set_text("loc_data", loc_total_str)
    set_text("loc_add", loc_add_str)
    set_text("loc_del", loc_del_str)
    set_text("loc_data_dots", make_dots(len("Lines of Code"), len(loc_right)))

    tree.write(svg_path, pretty_print=False, encoding="utf-8", xml_declaration=True)
    print(f"Updated {svg_path}")


def main() -> None:
    print(f"Syncing GitHub stats for {USERNAME}...")
    profile = fetch_graphql_profile(USERNAME)
    if profile is None:
        profile = fetch_rest_profile(USERNAME)

    print("Calculating lines of code across owned repositories...")
    loc_add, loc_del = fetch_lines_of_code(profile["owned_repo_names"])

    # Guard against transient zero results from GitHub stats endpoints
    if loc_add == 0 and loc_del == 0:
        loc_add = parse_existing_int("dark_mode.svg", "loc_add", 0)
        loc_del = parse_existing_int("dark_mode.svg", "loc_del", 0)
        print(f"Preserved previous LOC values: +{loc_add} / -{loc_del}")

    if profile["commits"] == 0:
        profile["commits"] = parse_existing_int("dark_mode.svg", "commit_data", 0)
        print(f"Preserved previous commit count: {profile['commits']}")

    stats = {
        "age": calculate_age(BIRTH_DATE),
        "repos": profile["repos"],
        "contributed": profile["contributed"],
        "stars": profile["stars"],
        "commits": profile["commits"],
        "followers": profile["followers"],
        "loc_add": loc_add,
        "loc_del": loc_del,
        "loc_total": loc_add + loc_del,
    }
    print("Synced stats:", stats)

    for svg_path in SVG_FILES:
        update_svg(svg_path, stats)

    print("All SVG files updated successfully!")


if __name__ == "__main__":
    main()
