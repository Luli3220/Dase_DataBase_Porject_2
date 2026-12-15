"""只请求榜单首页一次，也可在离线保存的 HTML 上重跑清洗。"""

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

URL = "https://movie.douban.com/top250"
DATA = Path(__file__).resolve().parents[1] / "data"


def clean_director(raw):
    parts = raw.strip().split()
    # 豆瓣榜单常见“中文名 English Name”形式；仅当首段含中文/非 ASCII 时截去后缀英文名，纯英文导演名保留全称。
    if parts and any(ord(ch) > 127 for ch in parts[0]):
        return parts[0]
    return " ".join(parts)


def parse(html, notes, fetched_at):
    soup = BeautifulSoup(html, "html.parser")
    movies = {}
    for item in soup.select(".grid_view > li"):
        sid = re.fullmatch(
            r"https://movie\.douban\.com/subject/(\d+)/", item.select_one(".hd a")["href"]
        )[1]
        if sid not in notes or sid in movies:
            continue
        credit, detail = item.select_one(".bd p").stripped_strings
        names = credit.split("主演:")[0].split("导演:")[-1].strip()
        if "..." in names or "…" in names:
            raise ValueError(f"{sid} 导演署名截断，需人工核对")
        directors = [clean_director(name) for name in names.split("/")]
        year, _, tags = (s.strip() for s in detail.split("/"))
        score = item.select_one(".rating_num")
        votes = re.search(r"(\d+)人评价", score.parent.get_text(strip=False))
        synopsis, a, first, b, second = notes[sid]
        # 只保留三条很短的榜单摘句。它们没有对应的用户星级。
        quote = item.select_one(".quote span")
        excerpt = (
            quote.get_text(strip=True) if quote and sid in {"1292052", "1291546", "1292722"} else ""
        )
        movies[sid] = dict(
            douban_id=int(sid),
            title=item.select_one(".title").get_text(strip=True),
            release_year=int(year),
            directors=directors,
            tags=list(dict.fromkeys(tags.split())),
            douban_score=float(score.text),
            douban_votes=int(votes[1]),
            fetched_at=fetched_at,
            synopsis=synopsis,
            chart_quote=excerpt,
            samples=[
                dict(username="_river", stars=a, body=first),
                dict(username="_reed", stars=b, body=second),
            ],
        )
    if missing := notes.keys() - movies.keys():
        raise ValueError(f"榜单缺失或页面格式变化，未写文件。缺少 {sorted(missing)}")
    return list(movies.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", type=Path, help="已保存的榜单 HTML，采集时间取文件修改时间")
    parser.add_argument("--out", type=Path, default=DATA / "movies.json")
    args = parser.parse_args()
    if args.html:
        html = args.html.read_text(encoding="utf-8")
        stamp = datetime.fromtimestamp(args.html.stat().st_mtime, timezone.utc)
    else:
        resp = requests.get(
            URL,
            headers={"User-Agent": "NewDoubanCourse/1.0 (educational sample)"},
            timeout=15,
            allow_redirects=False,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}，停止采集，保留已有样本")
        html = resp.content.decode("utf-8")
        stamp = datetime.now(timezone.utc)
    notes = json.loads((DATA / "notes.json").read_text(encoding="utf-8"))
    movies = parse(html, notes, stamp.isoformat(timespec="seconds"))
    payload = dict(
        source=URL,
        sample_origin="chart_quote 取自榜单摘句；简介、两组演示星级与短评由 AI 编写",
        movies=movies,
    )
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(movies)} 部电影 -> {args.out}")


if __name__ == "__main__":
    main()
