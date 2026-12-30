# -*- coding: utf-8 -*-

import logging
import re
from datetime import datetime, timedelta
from time import sleep
from typing import Optional, Set, Text, Dict
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from flexget import plugin
from flexget.components.sites import utils
from flexget.db_schema import versioned_base
from flexget.entry import Entry
from flexget.event import event
from flexget.manager import Session
from flexget.plugin import PluginError
from requests import Session as RequestsSession, PreparedRequest, RequestException
from requests.adapters import HTTPAdapter
from requests.auth import AuthBase
from sqlalchemy import Column, Unicode, Integer, DateTime
from sqlalchemy.orm import Session as OrmSession

from .utils import JSONEncodedDict

PLUGIN_NAME = 'kinozal'
SCHEMA_VER = 0

log = logging.getLogger(PLUGIN_NAME)
Base = versioned_base(PLUGIN_NAME, SCHEMA_VER)

BASE_URL = 'https://kinozal.me'

HOST_REGEXP = re.compile(
    r'^((?:(https?)://)?(?:www\.)?((?:[^.]+\.)?(kinozal\.(?:tv|guru|me))))(?:/.*)?$',
    flags=re.IGNORECASE)
LOGIN_REGEX = re.compile(
    r'^((?:(https?)://)?(?:www\.)?((?:[^.]+\.)?(kinozal\.(?:tv|guru|me))))/login\.php(\?.*)?$',
    flags=re.IGNORECASE)

AUTH_COOKIES = ('uid', 'pass')


# region KinozalAuthPlugin
class KinozalAccount(Base):
    __tablename__ = 'kinozal_accounts'
    id = Column(Integer, primary_key=True, autoincrement=True, nullable=False)
    username = Column(Unicode, index=True, nullable=False, unique=True)
    cookies = Column(JSONEncodedDict)
    expiry_time = Column(DateTime, nullable=False)

    def __init__(self, username: str, cookies: dict, expiry_time: datetime) -> None:
        self.username = username
        self.cookies = cookies
        self.expiry_time = expiry_time


def filter_auth_cookies(cookies: Optional[Dict]) -> Optional[Dict]:
    """Return only auth cookies, or None if some of them are missing."""
    result = {name: cookies[name] for name in AUTH_COOKIES if cookies and cookies.get(name)}
    return result if len(result) == len(AUTH_COOKIES) else None


def find_account_cookies(session: OrmSession, username: Text) -> Optional[Dict]:
    account = session.query(KinozalAccount).filter(KinozalAccount.username == username).first()
    if not account:
        return None

    cookies = filter_auth_cookies(account.cookies)
    if not cookies or account.expiry_time < datetime.now():
        session.delete(account)
        session.commit()
        return None

    return cookies


class SecretDict(dict):
    """FlexGet writes request arguments to the debug log, so the password must be hidden."""

    def __repr__(self) -> str:
        return '<hidden>'


class NoAuth(AuthBase):
    def __call__(self, r):
        return r


class KinozalAuth(AuthBase):
    def __init__(self, username: Text, password: Text, requests: RequestsSession,
                 cookies: Dict = None, session: OrmSession = None) -> None:
        self.__username = username
        self.__password = password
        self.__requests = requests
        self.__session = session
        self.__authenticating = False
        self.__cookies = cookies or self.__read_cookies()

    @property
    def authenticating(self) -> bool:
        return self.__authenticating

    def set_requests(self, requests: RequestsSession) -> None:
        self.__requests = requests

    @staticmethod
    def __try_authenticate(url, payload, requests: RequestsSession) -> Dict:
        match = Kinozal.match_url(url)
        if not match:
            raise PluginError('Invalid url `{0}`'.format(url))
        base_url = match['origin']

        # Do not send rejected cookies of the previous login
        for cookie in list(requests.cookies):
            if cookie.name in AUTH_COOKIES and Kinozal.match_url(cookie.domain.lstrip('.')):
                requests.cookies.clear(cookie.domain, cookie.path, cookie.name)

        for _ in range(5):
            response = requests.post('{0}/takelogin.php'.format(base_url), data=payload, auth=NoAuth())
            response.raise_for_status()

            # Do not use cookies of the session: they can contain cookies which are not related to this login
            cookies = {}
            for x in response.history + [response]:
                cookies.update(x.cookies.get_dict())
            cookies = filter_auth_cookies(cookies)
            if cookies:
                return cookies
            sleep(3)

        raise PluginError('Unable to obtain cookies from Kinozal. Looks like invalid username or password.')

    def __read_cookies(self) -> Optional[Dict]:
        if not self.__session:
            return None

        return find_account_cookies(self.__session, self.__username)

    def __write_cookies(self, cookies: Optional[Dict]) -> None:
        if not self.__session:
            return

        if not cookies:
            account = self.__session.query(KinozalAccount).filter(KinozalAccount.username == self.__username).first()
            if not account:
                return

            self.__session.delete(account)
            self.__session.commit()
            return

        self.__session.add(
            KinozalAccount(
                username=self.__username,
                cookies=cookies,
                expiry_time=datetime.now() + timedelta(days=1)))
        self.__session.commit()

    def __get_cookies(self, url) -> Dict:
        if self.__cookies:
            log.debug('Using previously saved cookie.')
            return self.__cookies

        log.debug('Kinozal cookie not found. Requesting new one.')
        payload_ = SecretDict(username=self.__username, password=self.__password)
        self.__authenticating = True
        try:
            self.__cookies = self.__try_authenticate(url, payload_, self.__requests)
        finally:
            self.__authenticating = False
        self.__write_cookies(self.__cookies)

        return self.__cookies

    def reset_cookies(self):
        self.__cookies = None
        self.__write_cookies(None)

    def prepare_request(self, request: PreparedRequest) -> PreparedRequest:
        match = Kinozal.match_url(request.url)
        if match:
            base_url = match['origin']
            # Keep other cookies of the request
            pairs = (x.strip().partition('=') for x in request.headers.get('Cookie', '').split(';'))
            cookies = {name: value for name, _, value in pairs if name}
            cookies.update(self.__get_cookies(base_url))
            request.headers['Cookie'] = '; '.join('{0}={1}'.format(key, val) for key, val in cookies.items())
        return request

    def __call__(self, request: PreparedRequest) -> PreparedRequest:
        return self.prepare_request(request)


class KinozalReAuthAdapter(HTTPAdapter):
    def __init__(self, auth: KinozalAuth):
        super().__init__()
        self.__auth = auth

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        response = super().send(request, stream, timeout, verify, cert, proxies)
        # Login uses the same session, so it must not cause another login
        if response.status_code == 302 and not self.__auth.authenticating:
            # Location can be relative
            redirect_location = urljoin(request.url, response.headers.get('location', ''))
            if LOGIN_REGEX.match(redirect_location):
                response.close()
                self.__auth.reset_cookies()
                request = self.__auth.prepare_request(request)
                response = super().send(request, stream, timeout, verify, cert, proxies)

        return response


class KinozalAuthPlugin(object):
    """Usage:

    kinozal_auth:
      username: 'username_here'
      password: 'password_here'
    """

    schema = {
        'type': 'object',
        'properties': {
            'username': {'type': 'string'},
            'password': {'type': 'string'}
        },
        "additionalProperties": False
    }

    auth_cache = {}

    def try_find_cookie(self, session: OrmSession, username: Text) -> Optional[Dict]:
        return find_account_cookies(session, username)

    def get_auth_handler(self, config: Dict, requests: RequestsSession) -> KinozalAuth:
        username = config.get('username')
        if not username or len(username) <= 0:
            raise PluginError('Username are not configured.')
        password = config.get('password')
        if not password or len(password) <= 0:
            raise PluginError('Password are not configured.')

        # The password can be changed in the config while the daemon is running
        cache_key = (username, password)
        with Session() as session:
            if cache_key not in self.auth_cache:
                cookies = self.try_find_cookie(session, username)
                auth_handler = KinozalAuth(username, password, requests, cookies, session)
                self.auth_cache[cache_key] = auth_handler
            else:
                auth_handler = self.auth_cache[cache_key]
                # Each task has its own session
                auth_handler.set_requests(requests)

        return auth_handler

    @plugin.priority(plugin.PRIORITY_DEFAULT)
    def on_task_start(self, task, config):
        auth = self.get_auth_handler(config, task.requests)
        task.requests.auth = auth

        adapter = KinozalReAuthAdapter(auth)
        task.requests.mount('https://', adapter)
        task.requests.mount('http://', adapter)

    # Run before all downloads
    @plugin.priority(plugin.PRIORITY_FIRST)
    def on_task_download(self, task, config):
        for entry in task.accepted:
            if entry.get('download_auth'):
                log.debug('entry %s already has auth set, skipping', entry)
                continue

            url = entry['url']

            match = Kinozal.match_url(url)
            if not match:
                log.debug('entry %s has invalid host, skipping', entry)
                continue

            username = config.get('username')
            log.debug('setting auth with username %s for %s', username, entry)
            entry['download_auth'] = self.get_auth_handler(config, task.requests)


# endregion


# region KinozalPlugin
DEFAULT_CATEGORY = 0
CATEGORIES = {
    'all': DEFAULT_CATEGORY,
    'serials': 1001,
    'movies': 1002,
    'cartoons': 1003
}

DEFAULT_QUALITY = 0
QUALITIES = {
    'all': DEFAULT_QUALITY,
    'hdrip': 1,  # DVD / BD(HD)   HDRip, BDRip
    'dvd': 2,  # dvd-5 / dvd-9,
    'hd': 3,  # hd 720p 1080p
    'remux': 4,  # Blu-Ray and Remux
    'tvrip': 5,  # TV Rips   HDTVRip
    '3d': 6  # 3D BDRip and other
}

DEFAULT_FILTER = 0
FILTER = {
    'none': DEFAULT_FILTER,
    'today': 1,
    'yesterday': 2,
    '3days': 3,
    'week': 4,
    'month': 5,
    '<1.3gb': 6,
    '1.3-2.2gb': 7,
    '2.2-4.0gb': 8,
    '4.0-9.5gb': 9,
    '>9.5gb': 10,
    'gold': 11,
    'silver': 12
}

DEFAULT_SORT = 0
SORT = {
    'default': DEFAULT_SORT,
    'date': 0,
    'seeds': 1,
    'leechers': 2,
    'size': 3,
    'comments': 4,
    'downloads': 5,
    'last_comment': 6
}

DEFAULT_SORT_ORDER = 0
SORT_ORDER = {
    'default': DEFAULT_SORT_ORDER,
    'desc': 0,
    'asc': 1
}

DETAILS_URL_REGEXP = re.compile(
    r'^https?://(?:www\.)?kinozal\.(?:tv|guru|me)/details\.php\?id=(\d+).*$',
    flags=re.IGNORECASE)
INFO_HASH_REGEXP = re.compile(r'^.*\s+(\w+)$', flags=re.IGNORECASE)


class KinozalSearchEntry(object):
    def __init__(self, id_: int, title: Text, url: Text) -> None:
        self.id = id_
        self.title = title
        self.url = url
        self.comments = 0
        self.size = 0
        self.seeds = 0
        self.leeches = 0
        self.date = None
        self.release = None


class KinozalParser(object):
    @staticmethod
    def parse_filesize(text_size: Text) -> int:
        prefix_order = {'': 0, 'к': 1, 'м': 2, 'г': 3, 'т': 4, 'п': 5}
        parsed_size = re.match(
            r'(\d+(?:[.,\s]\d+)*)(?:\s*)((?:[птгмк])?б)', text_size.strip().lower(), flags=re.UNICODE
        )
        if not parsed_size:
            raise ValueError('%s does not look like a file size' % text_size)
        amount = parsed_size.group(1)
        unit = parsed_size.group(2)
        if not unit.endswith('б'):
            raise ValueError('%s does not look like a file size' % text_size)
        unit = unit.rstrip('б')
        if unit not in prefix_order:
            raise ValueError('%s does not look like a file size' % text_size)
        order = prefix_order[unit]
        amount = float(amount.replace(',', '').replace(' ', ''))
        return (amount * (1024 ** order)) / 1024 ** 2

    @staticmethod
    def parse_topic_id(url: Text) -> Optional[int]:
        url_match = DETAILS_URL_REGEXP.search(url)
        if not url_match:
            return None
        return int(url_match.group(1))

    @staticmethod
    def parse_info_hash(html: Text) -> Optional[Text]:
        soup = BeautifulSoup(html, 'html.parser')
        hash_node = soup.find('li')
        if not hash_node:
            return None
        hash_node_text = hash_node.text
        match = INFO_HASH_REGEXP.search(hash_node_text)
        if not match:
            return None
        info_hash = match.group(1)
        return info_hash.lower()

    @staticmethod
    def parse_search_result(html: Text, base_url: Text) -> Optional[Set[KinozalSearchEntry]]:
        entries = set()

        table_class_regexp = re.compile(r'^t_peer.*$', flags=re.IGNORECASE)
        row_class_regexp = re.compile(r'^.*bg$', flags=re.IGNORECASE)

        soup = BeautifulSoup(html, 'html.parser')
        table_node = soup.find('table', class_=table_class_regexp)
        if table_node:
            row_nodes = table_node.find_all('tr', class_=row_class_regexp)
            for row_node in row_nodes:
                column_node = row_node.find('td', class_='nam')
                if column_node:
                    link_node = column_node.find('a')
                    if link_node:
                        title = link_node.text
                        url = link_node.get('href')
                        url = urljoin(base_url, url)
                        url_match = DETAILS_URL_REGEXP.search(url)
                        if not url_match:
                            continue

                        topic_id = int(url_match.group(1))

                        entry = KinozalSearchEntry(topic_id, title, url)
                        column_nodes = column_node.find_all('td')
                        if len(column_nodes) >= 6:
                            entry.comments = int(column_nodes[0].text)
                            entry.size = KinozalParser.parse_filesize(column_nodes[1].text)
                            entry.seeds = int(column_nodes[2].text)
                            entry.leeches = int(column_nodes[3].text)
                            entry.date = column_nodes[4].text
                            entry.release = column_nodes[5].text

                        entries.add(entry)

        return entries


class Kinozal(object):
    @staticmethod
    def match_url(url: Text) -> Optional[Dict]:
        match = HOST_REGEXP.match(url)
        if not match:
            return None

        return {
            'origin': match.group(1),
            'scheme': match.group(2),
            'host': match.group(3),
            'domain': match.group(4),
        }

    @staticmethod
    def get_info_hash(requests: RequestsSession, topic_id: int, base_url=BASE_URL) -> Optional[Text]:
        base_url = BASE_URL if not base_url else base_url
        response = requests.get('{0}/get_srv_details.php?id={1}&action=2'.format(base_url, topic_id))
        response.raise_for_status()
        return KinozalParser.parse_info_hash(response.text)

    @staticmethod
    def search(requests: RequestsSession, search_string, page=0,
               category=DEFAULT_CATEGORY, quality=DEFAULT_QUALITY,
               filter_=DEFAULT_FILTER, sort_by=DEFAULT_SORT,
               sort_order=DEFAULT_SORT_ORDER,
               base_url=BASE_URL) -> Optional[Set[KinozalSearchEntry]]:
        payload = {
            'page': page,
            's': search_string,
            'g': 0,  # where (0 - default)
            'c': category,
            'v': quality,
            'd': 0,  # year (0 - default)
            'w': filter_,
            't': sort_by,
            'f': sort_order
        }

        base_url = BASE_URL if not base_url else base_url

        response = requests.get('{0}/browse.php'.format(base_url), params=payload)
        response.raise_for_status()

        return KinozalParser.parse_search_result(response.text, response.url)


class KinozalPlugin(object):
    """Kinozal urlrewriter/search plugin."""

    schema = {
        'oneOf': [
            {'type': 'boolean'},
            {'type': 'string'},
            {
                'type': 'object',
                'properties': {
                    'origin': {'type': 'string'},
                    'category': {
                        'oneOf': [
                            {'type': 'string', 'enum': list(CATEGORIES)},
                            {'type': 'integer'}
                        ]
                    },
                    'quality': {
                        'oneOf': [
                            {'type': 'string', 'enum': list(QUALITIES)},
                            {'type': 'integer'}
                        ]
                    },
                    'filter': {
                        'oneOf': [
                            {'type': 'string', 'enum': list(FILTER)},
                            {'type': 'integer'}
                        ]
                    },
                    'sort_by': {
                        'oneOf': [
                            {'type': 'string', 'enum': list(SORT)},
                            {'type': 'integer'}
                        ]
                    },
                    'sort_order': {
                        'oneOf': [
                            {'type': 'string', 'enum': list(SORT_ORDER)},
                            {'type': 'integer'}
                        ]
                    },
                },
                'additionalProperties': False
            }
        ]
    }

    def url_rewritable(self, task, entry):
        return KinozalParser.parse_topic_id(entry['url']) is not None

    def url_rewrite(self, task, entry):
        url = entry['url']

        match = Kinozal.match_url(url)
        if not match:
            log.warning("Url don't matched: {0}".format(url))
            return False
        base_url = match['origin']

        topic_id = KinozalParser.parse_topic_id(url)
        if not topic_id:
            log.warning("Url don't matched: {0}".format(url))
            return False

        entry['original_url'] = url

        url = '{0}/download.php?id={1}'.format(base_url, topic_id)
        entry['url'] = url

        return True

    @plugin.priority(plugin.PRIORITY_LAST)
    def on_task_filter(self, task, config):
        if not config:
            log.debug('Filter disabled, skipping')
            return
        for entry in task.entries:
            url = entry['url']

            match = Kinozal.match_url(url)
            if not match:
                log.debug('Invalid url `{0}`, skipping'.format(url))
                continue
            base_url = match['origin']

            topic_id = KinozalParser.parse_topic_id(url)
            if not topic_id:
                log.debug('Invalid url `{0}`, skipping'.format(url))
                continue
            if 'torrent_info_hash' not in entry:
                log.debug('Entry {0} has no torrent_info_hash, skipping'.format(entry))
                continue
            torrent_info_hash = entry['torrent_info_hash'].lower()
            info_hash = Kinozal.get_info_hash(task.requests, topic_id, base_url=base_url)
            log.debug('Equals hash info {0} with {1}...'.format(torrent_info_hash, info_hash))
            if torrent_info_hash == info_hash:
                entry.reject('Already up-to-date torrent with this infohash')
                continue

            entry['torrent_info_hash'] = info_hash
            entry.accept()

    def search(self, task, entry, config=None):
        base_url = None
        if isinstance(config, str):
            base_url = config

        if not isinstance(config, dict):
            config = {}

        base_url = config.get('origin', BASE_URL) if not base_url else base_url
        match = Kinozal.match_url(base_url)
        if not match:
            raise PluginError('Invalid origin: {0}'.format(base_url))

        category = config.get('category', DEFAULT_CATEGORY)
        if not isinstance(category, int):
            category = CATEGORIES.get(category, DEFAULT_CATEGORY)

        quality = config.get('quality', DEFAULT_QUALITY)
        if not isinstance(quality, int):
            quality = QUALITIES.get(quality, DEFAULT_QUALITY)

        filter = config.get('filter', DEFAULT_FILTER)
        if not isinstance(filter, int):
            filter = FILTER.get(filter, DEFAULT_FILTER)

        sort_by = config.get('sort_by', DEFAULT_SORT)
        if not isinstance(sort_by, int):
            sort_by = SORT.get(sort_by, DEFAULT_SORT)

        sort_order = config.get('sort_order', DEFAULT_SORT_ORDER)
        if not isinstance(sort_order, int):
            sort_order = SORT_ORDER.get(sort_order, DEFAULT_SORT_ORDER)

        entries = set()
        for search_string in entry.get('search_strings', [entry['title']]):
            try:
                search_result = Kinozal.search(task.requests, search_string,
                                               category=category, quality=quality,
                                               filter_=filter, sort_by=sort_by,
                                               sort_order=sort_order,
                                               base_url=base_url)
            except RequestException as e:
                log.error("Error while fetching page: {0}".format(e))
                sleep(3)
                continue
            sleep(3)

            for search_entry in search_result:
                entry = Entry()
                entry['title'] = search_entry.title
                entry['url'] = search_entry.url
                entry['torrent_seeds'] = search_entry.seeds
                entry['torrent_leeches'] = search_entry.leeches
                entry['content_size'] = search_entry.size
                entry['search_sort'] = utils.torrent_availability(search_entry.seeds, search_entry.leeches)

                # info_hash = Kinozal.get_info_hash(task.requests, search_entry.id)
                # if info_hash:
                #     entry['torrent_info_hash'] = info_hash

                entries.add(entry)

        return entries


# endregion


@event('plugin.register')
def register_plugin():
    plugin.register(KinozalAuthPlugin, PLUGIN_NAME + '_auth', api_ver=2)
    plugin.register(KinozalPlugin, PLUGIN_NAME, interfaces=['urlrewriter', 'search', 'task'], api_ver=2)
