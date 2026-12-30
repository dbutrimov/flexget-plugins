# -*- coding: utf-8 -*-

import logging
from threading import RLock
from time import monotonic, sleep
from typing import Dict, Optional, Text
from urllib.parse import urlparse

from flexget import plugin
from flexget.event import event
from flexget.plugin import PluginError
from flexget.utils.requests import Session
from requests import PreparedRequest, RequestException, Response, Session as RequestsSession
from requests.utils import rewind_body

PLUGIN_NAME = 'flaresolverr'

CF_CLEARANCE_COOKIE_NAME = 'cf_clearance'

# How long the solver may work on a challenge, in seconds
SOLVE_TIMEOUT = 60
# Extra time to receive the answer. The total must stay below a typical reverse proxy timeout (90 seconds)
SOLVE_TIMEOUT_GAP = 15
CONNECT_TIMEOUT = 10
# A failure which is faster than this is repeated once, e.g. when the solver is restarting. In seconds
QUICK_FAILURE_TIME = 5
QUICK_FAILURE_RETRY_DELAY = 3
# How long to leave a host alone when the solver has failed, in seconds
SOLVER_FAILURE_DELAY = 60
# How long to leave a host alone when it has rejected a new cookie, in seconds
REJECTED_COOKIE_DELAY = 10 * 60

log = logging.getLogger(PLUGIN_NAME)


class ChallengeError(Exception):
    pass


class Clearance(object):
    """The cookie is only valid together with the user agent (and the IP address) it was issued for."""

    def __init__(self, value: Text, domain: Text, path: Text, user_agent: Text) -> None:
        self.value = value
        self.domain = domain
        self.path = path
        self.user_agent = user_agent


class FlareSolverrClient(object):
    """Client for FlareSolverr and compatible services (e.g. Byparr)."""

    def __init__(self, endpoint: Text) -> None:
        self.__endpoint = endpoint

    def solve(self, url: Text) -> Clearance:
        # Only GET is supported by all the services. It is enough: the original request is repeated by the hook.
        payload = {'cmd': 'request.get', 'url': url, 'maxTimeout': SOLVE_TIMEOUT * 1000}

        try:
            # A clean session: auth, cookies and headers of the task must not get to the solver
            with RequestsSession() as session:
                response = session.post(
                    self.__endpoint, json=payload, timeout=(CONNECT_TIMEOUT, SOLVE_TIMEOUT + SOLVE_TIMEOUT_GAP))
        except RequestException as e:
            raise ChallengeError('Solver is unavailable: {0}'.format(e))

        try:
            content = response.json()
        except ValueError:
            content = None
        if not isinstance(content, dict):
            raise ChallengeError('Unexpected response from solver (HTTP {0})'.format(response.status_code))

        solution = content.get('solution')
        if content.get('status') != 'ok' or not solution:
            message = content.get('message') or content.get('detail')
            raise ChallengeError('Solver failed (HTTP {0}): {1}'.format(response.status_code, message))

        user_agent = solution.get('userAgent')
        for cookie in solution.get('cookies') or []:
            if cookie.get('name') == CF_CLEARANCE_COOKIE_NAME and cookie.get('value') and user_agent:
                return Clearance(
                    cookie['value'], cookie.get('domain') or urlparse(url).hostname,
                    cookie.get('path') or '/', user_agent)

        raise ChallengeError('Solver did not return "{0}" cookie: {1}'.format(
            CF_CLEARANCE_COOKIE_NAME, content.get('message')))


class FlareSolverr(object):
    """
    Response hook, which solves a cloudflare challenge and repeats the challenged request.

    The hook gets the final request, so it works along with any auth handlers and adapters of the session.
    """

    # Shared between tasks
    clearances: Dict[Text, Clearance] = {}
    failures: Dict[Text, float] = {}
    lock = RLock()

    def __init__(self, endpoint: Text, session: RequestsSession) -> None:
        self.__client = FlareSolverrClient(endpoint)
        self.__session = session

    def __call__(self, response: Response, **kwargs) -> Response:
        if not self.is_challenge(response):
            return response

        host = urlparse(response.url).hostname
        rejected = self.__get_sent_cookie(response.request)

        # The second attempt is for the case when the cached clearance is expired
        for _ in range(2):
            clearance, is_new = self.__get_clearance(host, response.url, rejected)
            if not clearance:
                return response

            response = self.__repeat(response, clearance, **kwargs)
            if not self.is_challenge(response):
                return response

            rejected = clearance.value
            if is_new:
                break

        log.error('"{0}" does not accept the new "{1}" cookie. Make sure that FlexGet and the solver '
                  'use the same IP address (including IPv4/IPv6).'.format(host, CF_CLEARANCE_COOKIE_NAME))
        with self.lock:
            self.clearances.pop(host, None)
            self.failures[host] = monotonic() + REJECTED_COOKIE_DELAY
        return response

    @staticmethod
    def is_challenge(response: Response) -> bool:
        return response.headers.get('cf-mitigated', '').lower() == 'challenge'

    @staticmethod
    def __parse_cookies(request: PreparedRequest) -> Dict[Text, Text]:
        pairs = (x.strip().partition('=') for x in request.headers.get('Cookie', '').split(';'))
        return {name: value for name, _, value in pairs if name}

    def __get_sent_cookie(self, request: PreparedRequest) -> Optional[Text]:
        """Return the cookie, which was rejected with this request."""
        value = self.__parse_cookies(request).get(CF_CLEARANCE_COOKIE_NAME)
        for clearance in list(self.clearances.values()):
            # The cookie was sent with a wrong user agent, so it can still be valid
            if clearance.value == value and clearance.user_agent != request.headers.get('User-Agent'):
                return None
        return value

    def __get_clearance(self, host: Text, url: Text, rejected: Optional[Text]) -> (Optional[Clearance], bool):
        # The lock prevents solving the same challenge several times
        with self.lock:
            clearance = self.clearances.get(host)
            if clearance and clearance.value != rejected:
                return clearance, False
            self.clearances.pop(host, None)

            if self.failures.get(host, 0) > monotonic():
                log.warning('Challenge for "{0}" has failed recently - skip.'.format(host))
                return None, False

            log.info('Solving challenge for "{0}"...'.format(host))
            try:
                clearance = self.__solve(url)
            except ChallengeError as e:
                log.error('Unable to solve challenge for "{0}": {1}'.format(host, e))
                self.failures[host] = monotonic() + SOLVER_FAILURE_DELAY
                return None, False

            log.info('Challenge for "{0}" is solved.'.format(host))
            self.failures.pop(host, None)
            self.clearances[host] = clearance
            return clearance, True

    def __solve(self, url: Text) -> Clearance:
        # The solver opens the page without the credentials of the task
        parsed_url = urlparse(url)
        url = parsed_url._replace(netloc=parsed_url.netloc.rpartition('@')[2]).geturl()

        started = monotonic()
        try:
            return self.__client.solve(url)
        except ChallengeError as e:
            if monotonic() - started > QUICK_FAILURE_TIME:
                raise
            log.warning('{0}. Trying again...'.format(e))

        sleep(QUICK_FAILURE_RETRY_DELAY)
        return self.__client.solve(url)

    def __repeat(self, response: Response, clearance: Clearance, **kwargs) -> Response:
        # Use the clearance for the next requests of the session
        self.__session.headers['User-Agent'] = clearance.user_agent
        self.__session.cookies.set(
            CF_CLEARANCE_COOKIE_NAME, clearance.value, domain=clearance.domain, path=clearance.path)

        # Release the connection
        response.content
        response.close()

        request = response.request.copy()
        if request._body_position is not None:
            rewind_body(request)

        cookies = self.__parse_cookies(request)
        cookies[CF_CLEARANCE_COOKIE_NAME] = clearance.value
        request.headers['Cookie'] = '; '.join('{0}={1}'.format(k, v) for k, v in cookies.items())
        request.headers['User-Agent'] = clearance.user_agent

        return response.connection.send(request, **kwargs)

    @classmethod
    def create_solverr(cls, endpoint: Text, session: RequestsSession = None) -> RequestsSession:
        """Add the hook to the session. Creates a new session if it is not specified."""
        if session is None:
            session = Session()

        hooks = session.hooks['response']
        if not any(isinstance(x, cls) for x in hooks):
            hooks.append(cls(endpoint, session))

        return session


class FlareSolverrPlugin(object):
    """
        Plugin that enables scraping of cloudflare protected sites.
        Works for all plugins, which use the session of the task (`task.requests`).

        Example::
          flaresolverr: 'http://localhost:8191/v1'

          flaresolverr:
            endpoint: 'http://localhost:8191/v1'
        """

    schema = {
        'oneOf': [
            {'type': 'string'},
            {
                'type': 'object',
                'properties': {
                    'endpoint': {'type': 'string'}
                },
                'additionalProperties': False
            }
        ]
    }

    # Run before auth plugins: they can perform requests on start
    @plugin.priority(253)
    def on_task_start(self, task, config):
        endpoint: Optional[str]

        if isinstance(config, str):
            endpoint = config
        else:
            endpoint = config.get('endpoint')

        if not endpoint or len(endpoint) <= 0:
            raise PluginError('FlareSolverr endpoint are not configured.')

        FlareSolverr.create_solverr(endpoint, session=task.requests)


@event('plugin.register')
def register_plugin():
    plugin.register(FlareSolverrPlugin, PLUGIN_NAME, api_ver=2)
