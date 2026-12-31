""" Put the good nodes from the seeder's dump in a Cloudflare DNS name. Run it every half hour or so from cron. """
import argparse
import ipaddress
import logging
import os
import sys
import time

import cf
import config
import errors
import parser

MAX_SEEDS = 25
MAX_DUMP_AGE = 3 * 3600  # the seeder writes the dump every 53 minutes once it has run for a while

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

logger = logging.getLogger(__name__)


def fixed_seeds(configuration):

    """ The nodes to list whatever the crawler finds: cf_fixed_seeds="1.2.3.4, 5.6.7.8" """

    text = config.value(configuration, 'cf_fixed_seeds')
    return [str(ipaddress.ip_address(x)) for x in text.replace(',', ' ').split()]


def crawled_seeds(configuration):

    """ The good nodes from the dump, best first. None if the dump can't be relied on. """

    path = os.path.join(BASE, config.value(configuration, 'cf_seed_dump'))
    port = config.value(configuration, 'wallet_port')
    try:
        age = time.time() - os.path.getmtime(path)
        if age > MAX_DUMP_AGE:
            logger.warning("%s is %d hours old. Is the seeder running?", path, age // 3600)
            return None
        return [str(ipaddress.ip_address(x)) for x in parser.read_seed_dump(path, port)]
    except OSError:
        logger.warning("%s not found. Has the seeder run for two minutes?", path)
    except errors.SeedsNotFound as e:
        logger.warning("%s", e)
    return None


def main():

    """ Main entry point. """

    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument('--dry-run', action='store_true', help="only show what would change")
    arguments = arguments.parse_args()

    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format='%(asctime)s %(message)s')

    configuration = config.read_local_config()
    fixed = fixed_seeds(configuration)
    crawled = crawled_seeds(configuration)
    if not fixed and crawled is None:
        raise errors.SeedsNotFound("No good nodes and no cf_fixed_seeds: nothing changed")

    wanted = list(dict.fromkeys(fixed + (crawled or [])))[:MAX_SEEDS]
    cloudflare = cf.CloudflareSeeder.from_configuration(configuration)
    current = cloudflare.get_records()

    to_add = [ip for ip in wanted if ip not in current]
    to_unproxy = [ip for ip in wanted if ip in current and current[ip].get('proxied')]
    # When the crawler has a problem the nodes it found earlier stay
    to_delete = [ip for ip in current if ip not in wanted] if crawled is not None else []

    logger.info("%s: %d nodes now, %d wanted, %d to add, %d to remove", cloudflare.fqdn, len(current), len(wanted),
                len(to_add), len(to_delete))
    if arguments.dry_run:
        logger.info("Dry run. Add: %s. Remove: %s. Proxy off: %s", to_add, to_delete, to_unproxy)
        return

    failed = []

    def attempt(ip, change, *record):
        # One address that Cloudflare refuses must not hold up the others
        try:
            change(ip, *record)
            return True
        except errors.CloudflareError as e:
            logger.error("%s: %s", ip, e)
            failed.append(ip)
            return False

    # First add, so the name is never without addresses
    added = [ip for ip in to_add if attempt(ip, cloudflare.add)]
    for ip in to_unproxy:
        attempt(ip, cloudflare.unproxy, current[ip])
    if added or any(ip in current for ip in wanted):
        for ip in to_delete:
            attempt(ip, cloudflare.delete, current[ip])
    if failed:
        raise errors.CloudflareError("{} of the changes failed, see above".format(len(failed)))


if __name__ == "__main__":
    try:
        main()
    except (errors.SeedsNotFound, errors.ZoneNotFound, errors.CloudflareError, ValueError) as error:
        print("ERROR: {}".format(error))
        sys.exit(1)
