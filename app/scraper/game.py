import re
import httpx
import asyncio
from bs4 import BeautifulSoup, Tag
from itertools import zip_longest
from urllib.parse import urljoin, quote
from app.scraper.utils import sluggify, request_with_retries


class GameNotFoundError(Exception):
    """Raised when a page ID doesn't exist/is not related to a game's page on PCGW."""


class Game:
    def __init__(self, pid: int, session: httpx.AsyncClient, BASE_URL: str, API: str):
        self.BASE_URL = BASE_URL
        self.API = API
        self.pid = pid
        self.session = session
        self._title = None

        self._soup = None
        self._info_loaded = None
        self._page_loaded = False

    async def download_page(self):
        if self._page_loaded:
            return

        params = {
            "action": "parse",
            "format": "json",
            "pageid": f"{self.pid}",
            "prop": "text",
        }
        response = await request_with_retries(
            self.session, "GET", self.API, params=params
        )
        response_data = response.json()
        if "error" in response_data:
            err = response_data["error"]
            err_code, err_info = (
                err.get("code", ""),
                err.get("info", "Unknown MediaWiki Error"),
            )
            if err_code in ("missingtitle", "nosuchpageid"):
                raise GameNotFoundError(f"{self.pid} not found : {err_info}")
            raise RuntimeError(f"PCGW Parse error: {err_info}")

        data = response_data.get("parse", {})

        if not data:
            raise GameNotFoundError(f"No parse data found for {self.pid}.")

        content, self._title = data["text"]["*"], data["title"]
        self._soup = BeautifulSoup(content, "html.parser")
        self._page_loaded = True

    @property
    def soup(self) -> BeautifulSoup:
        if not self._page_loaded:
            raise RuntimeError(
                "Page not downloaded. You must 'await download_page()' first."
            )
        return self._soup

    @property
    def title(self) -> str:
        if not self._page_loaded:
            raise RuntimeError(
                "Page not downloaded. You must 'await download_page()' first."
            )
        return self._title

    def _clean_tags(self, td: Tag, sep: str = " ", strip: bool = True) -> str:
        for sup in td.find_all("sup"):
            sup.decompose()

        for breaks in td.find_all("br"):
            breaks.replace_with(" ")

        for a in td.find_all("a"):
            text = a.get_text(strip=True)
            href = a.get("href", "")
            if href and href.startswith("/"):
                full_url = urljoin(self.BASE_URL, href)
            elif href and href.startswith("#"):
                full_url = urljoin(
                    self.BASE_URL, f"wiki/{quote(self.title.replace(' ', '_'))}{href}"
                )
            else:
                full_url = href

            a.replace_with(f"[{text}]({full_url})")  # Markdown syntax for hyperlink

        cleaned = td.get_text(separator=sep, strip=strip)
        return cleaned

    def game_data(self) -> dict:
        gd_data = {}
        gd_content = ("Config_File_Location", "Save_Game_File_Location")

        for index, gd_table in enumerate(self.soup.select("#table-gamedata")):
            if index >= len(gd_content):
                break

            gd_rows = gd_table.find_all(["th", "td"])
            system = gd_content[index]
            cleaned = [
                self._clean_tags(data, "", False).strip() for data in gd_rows[2:]
            ]  # we are starting from index 2 to skip content of first heading row
            gd_data[system] = list(zip(cleaned[::2], cleaned[1::2]))

        return gd_data

    def get_taxonomy(self) -> dict:
        thead = self.soup.find("th", string="Taxonomy")
        if not thead:
            return {}

        # if taxonomy table exists then atleast one row would be there, no need to add another safety check(?)
        taxo_parent_row = thead.find_parent("tr")
        if not taxo_parent_row:
            return {}

        taxo_final_data = {}

        for row in taxo_parent_row.find_next_siblings("tr")[:-1]:
            taxo_row = row.find_all("td")
            if taxo_row:
                cleaned = [self._clean_tags(data) for data in taxo_row]
                if cleaned:
                    taxo_final_data[cleaned[0]] = cleaned[1:]

        return taxo_final_data

    def clean_cargo_query(self, response: dict) -> dict:
        cargo_query = response.get("cargoquery", [])
        if not cargo_query or not (cleaned := cargo_query[0].get("title")):
            raise GameNotFoundError(f"No cargo gamedata found for {self.pid}.")

        for key, value in cleaned.items():
            if key == "name":
                continue

            if not value:
                cleaned[key] = None
                continue

            cleaned_value = re.split(
                r"\s*(?:[,;]\s*)+", (re.sub(r"[^,:;]+:", "", value).strip(" ,;"))
            )
            cleaned[key] = cleaned_value

        platforms = cleaned.get("Available on") or ["TBA"]
        release_dates = cleaned.get("released") or ["TBA"]

        cleaned["released"] = dict(
            zip_longest(platforms, release_dates, fillvalue="TBA")
        )  # zip_longest avoids the shortcoming of standard zip function by filling in values for shorter list
        return cleaned

    async def info(self) -> dict:
        if self._info_loaded:
            return self._info_loaded

        params = {
            "action": "cargoquery",
            "format": "json",
            "tables": "Game",
            "fields": "Game._pageName=name,Game.Developers=developers,Game.Engines=engines,Game.Available_on,Game.Released=released,Game.Publishers=publishers",
            "where": f'Game._pageID="{self.pid}"',
        }

        response = await request_with_retries(
            self.session, "GET", self.API, params=params
        )
        data = response.json()
        if "error" in data:
            err_info = data["error"].get("info", "Unknown Mediawiki Error.")
            raise RuntimeError(f"PCGW CargoQuery error: {err_info}")
        result = self.clean_cargo_query(data)

        self._info_loaded = result
        return self._info_loaded

    def _get_table_rows(
        self, tag: str, table_name: str | None = None, head: bool = False
    ):
        if table_name:
            table_id = f"#table-{table_name}-{tag}"
        else:
            table_id = f"#table-{tag}"
        settings = self.soup.select(f"{table_id} > tbody > tr:not(:first-child)")

        def generate():
            for rows in settings:
                for br in rows.find_all("br"):
                    br.replace_with("\n")
                yield rows.find_all(["th", "td"])

        if head:
            first_row = self.soup.select(f"{table_id} > tbody > tr:first-child")
            if first_row:
                headers = [header.get_text() for header in first_row[0].find_all("th")]
            else:
                headers = []
            return headers, generate()
        else:
            return generate()

    def _extract_table(self, tag: str, table: str | None = None):
        result = {"name": self.title, f"{tag}": {}}

        for row_data in self._get_table_rows(tag, table):
            row = []

            for index, data in enumerate(row_data):
                if index == 0:
                    value = data.get_text()
                elif index == 1:
                    div = data.find("div")
                    value = div.get("title") if div else ""
                else:
                    if tag == "video" and len(row_data) == 4 and index == 2:
                        continue
                    value = self._clean_tags(data, "", False)
                row.append(re.sub(r"\s+", " ", value).strip())

            feature, state, notes = row

            result[f"{tag}"][sluggify(feature)] = {
                "name": feature,
                "state": state if state else "Unknown",
                "notes": notes if notes else None,
            }
        return result

    def video(self):
        return self._extract_table("video", "settings")

    def audio(self):
        return self._extract_table("audio", "settings")

    def api_middleware(self):
        api_trs = self._get_table_rows("api")
        exec_headers, api_exec_trs = self._get_table_rows("executable", "api", True)
        middleware_trs = self._get_table_rows("middleware")

        result = {"name": self.title, "api": {}, "executable": {}, "middleware": {}}

        for row_data in api_trs:
            api_row = []

            for index, data in enumerate(row_data):
                if index == 2:
                    value = self._clean_tags(data, strip=True)
                else:
                    value = data.get_text()
                    if not value and index == 1:
                        div = data.find("div")
                        value = div.get("title") if div else ""
                api_row.append(value.strip())

            graphics_api, support, api_notes = api_row

            result["api"][sluggify(graphics_api)] = {
                "name": graphics_api,
                "support": (support if not support.isdigit() else float(support))
                if support
                else "Unknown",
                "notes": api_notes if api_notes else None,
            }

        exec_headers = exec_headers[1:-1]
        for exec_data in api_exec_trs:
            platform, e_notes = (
                exec_data[0].get_text(strip=True),
                self._clean_tags(exec_data[-1], strip=True),
            )
            version = []
            for header, data in zip(exec_headers, exec_data[1:-1]):
                div = data.find("div")
                support_class = div.get("class", []) if div else []
                if "tickcross-true" in support_class:
                    version.append(header)

                elif "tickcross-hackable" in support_class:
                    version.append(f"{header} (Hackable)")

            result["executable"][sluggify(platform)] = {
                "name": platform,
                "version": version if version else "Unknown",
                "notes": e_notes if e_notes else None,
            }

        if middleware_trs:
            for mw_data in middleware_trs:
                mw_row = []

                for index, data in enumerate(mw_data):
                    if index == 0:
                        value = data.get_text(strip=True)
                    else:
                        value = self._clean_tags(data)
                    mw_row.append(value)

                _type, mw, mw_notes = mw_row

                result["middleware"][sluggify(_type)] = {
                    "type": _type,
                    "middleware": mw,
                    "notes": mw_notes if mw_notes else None,
                }

        return result

    async def get_all(self) -> dict:
        await asyncio.gather(self.download_page(), self.info())

        api_mw_data = self.api_middleware()

        final_info = self._info_loaded
        final_info["taxonomy"] = self.get_taxonomy()

        return {
            "_id": self.pid,
            "name": self.title,
            "game_data": self.game_data(),
            "video": self.video().get("video", {}),
            "audio": self.audio().get("audio", {}),
            "info": final_info,
            "api": api_mw_data.get("api", {}),
            "executable": api_mw_data.get("executable", {}),
            "middleware": api_mw_data.get("middleware", {}),
        }
