""" Cloudflare interface: the few calls needed, with the standard library only. """
import ipaddress
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

import errors

logger = logging.getLogger(__name__)

API = os.environ.get('CF_API_URL', 'https://api.cloudflare.com/client/v4')


class CloudflareSeeder(object):

    """ The A and AAAA records of one name. No other name, and no other type of record, is changed. """

    @staticmethod
    def from_configuration(configuration):

        """ Return an instance from a configuration dict. """

        def value(key):
            text = configuration.get(key) or ''
            return (text.split('"')[1] if text.count('"') > 1 else text).strip()

        for key in ('cf_domain', 'cf_domain_prefix', 'cf_api_key'):
            if not value(key):
                raise errors.CloudflareError("{} is not set in settings.conf".format(key))

        return CloudflareSeeder(value('cf_username'), value('cf_api_key'), value('cf_domain'), value('cf_domain_prefix'))

    def __init__(self, user, key, domain, name):

        # With a username the key is the account's global key, without one an API token (safer: it can be
        # limited to editing the DNS of one domain)
        if user:
            self.headers = {'X-Auth-Email': user, 'X-Auth-Key': key}
        else:
            self.headers = {'Authorization': 'Bearer ' + key}
        self.headers['Content-Type'] = 'application/json'
        self.domain = domain
        self.fqdn = '{}.{}'.format(name, domain)
        self._zone_id = None

    def _call(self, method, path, params=None, data=None):

        url = API + path + ('?' + urllib.parse.urlencode(params) if params else '')
        request = urllib.request.Request(url, method=method, headers=self.headers,
                                         data=json.dumps(data).encode() if data is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                reply = json.loads(response.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors='replace')
            try:
                body = '; '.join('{} {}'.format(x.get('code'), x.get('message')) for x in json.loads(body)['errors'])
            except (ValueError, KeyError, TypeError, AttributeError):
                body = body[:200]
            raise errors.CloudflareError("{} {}: HTTP {} {}".format(method, path.split('/')[-1], e.code, body))
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise errors.CloudflareError("Cloudflare can't be reached: {}".format(e))
        if not reply.get('success'):
            raise errors.CloudflareError(str(reply.get('errors')))
        return reply

    @property
    def zone_id(self):

        """ Look the zone up by its name, once. """

        if self._zone_id is None:
            zones = self._call('GET', '/zones', {'name': self.domain})['result']
            if len(zones) != 1:
                raise errors.ZoneNotFound("Found {} zones named {}. Is the domain right, and may the key read it?".format(len(zones), self.domain))
            self._zone_id = zones[0]['id']
        return self._zone_id

    def _records(self):
        return '/zones/{}/dns_records'.format(self.zone_id)

    def get_records(self):

        """ Return {ip: record} of the name. """

        found = []
        page = pages = 1
        while page <= pages:
            reply = self._call('GET', self._records(), {'name': self.fqdn, 'per_page': 100, 'page': page})
            found.extend(x for x in reply['result'] if x['name'].lower() == self.fqdn.lower())
            pages = (reply.get('result_info') or {}).get('total_pages') or 1
            page += 1

        blocking = [x['type'] for x in found if x['type'] in ('NS', 'CNAME')]
        if blocking:
            raise errors.CloudflareError("{} has a {} record. Delete it in Cloudflare first: a name can't have that "
                                         "and addresses.".format(self.fqdn, blocking[0]))
        return {str(ipaddress.ip_address(x['content'])): x for x in found if x['type'] in ('A', 'AAAA')}

    def add(self, ip):
        # Not proxied: Cloudflare's proxy passes on web traffic only, so the nodes could not be reached
        self._call('POST', self._records(), data={
            'name': self.fqdn, 'type': 'AAAA' if ':' in ip else 'A', 'content': ip, 'ttl': 300, 'proxied': False})
        logger.info("Added %s", ip)

    def unproxy(self, ip, record):
        self._call('PATCH', self._records() + '/' + record['id'], data={'proxied': False, 'ttl': 300})
        logger.info("Switched off the proxy for %s", ip)

    def delete(self, ip, record):
        self._call('DELETE', self._records() + '/' + record['id'])
        logger.info("Removed %s", ip)
