# -*- coding: utf-8 -*-

import unittest
from unittest import mock

import requests
import urllib3.util.connection

from plugins.kinozal import KinozalReAuthAdapter
from . import config, kinozal, flaresolverr, clearance, ContentType


class TestKinozal(unittest.TestCase):
    def setUp(self):
        clearance_endpoint = config.find_endpoint('clearance')
        flaresolverr_endpoint = config.find_endpoint('flaresolverr')
        secrets = config.get_secrets('kinozal')
        self._username = secrets['username']
        self._password = secrets['password']

        if clearance_endpoint:
            self._requests = clearance.Clearance.create_clearance(clearance_endpoint)
        elif flaresolverr_endpoint:
            self._requests = flaresolverr.FlareSolverr.create_solverr(flaresolverr_endpoint)
            # The clearance is bound to the IP address, and the solver usually works in docker without IPv6
            patcher = mock.patch.object(urllib3.util.connection, 'HAS_IPV6', False)
            patcher.start()
            self.addCleanup(patcher.stop)
        else:
            self._requests = requests.Session()

        self._auth = kinozal.KinozalAuth(self._username, self._password, self._requests)
        self._requests.auth = self._auth

        adapter = KinozalReAuthAdapter(self._auth)
        self._requests.mount('https://', adapter)
        self._requests.mount('http://', adapter)

    def tearDown(self):
        self._requests.close()

    def test_search(self):
        search_result = kinozal.Kinozal.search(self._requests, "game of thrones")
        for entry in search_result:
            print(u"[{0}] {1} -> {2}".format(entry.id, entry.title, entry.url))

    def test_info_hash(self):
        topic_id = 1947026
        info_hash = kinozal.Kinozal.get_info_hash(self._requests, topic_id)
        print(u"{0} -> {1}".format(topic_id, info_hash))
        self.assertEqual(len(info_hash), 40, "The hash has invalid length: {0}".format(info_hash))

    def test_download(self):
        topic_id = 1947026
        url = '{0}/download.php?id={1}'.format(kinozal.BASE_URL, topic_id)
        response = self._requests.get(url)
        response.raise_for_status()
        ContentType.raise_not_torrent(response)

        content_type = response.headers['Content-Type'].lower()
        print(u"{0} -> {1}".format(topic_id, content_type))

        self.assertEqual(content_type, "application/x-bittorrent",
                         "The response has invalid content type: {0}".format(content_type))


if __name__ == '__main__':
    unittest.main()
