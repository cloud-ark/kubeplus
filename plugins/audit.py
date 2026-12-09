import sys
import json


def matches(event, kind, instance):
	# Each request is logged in several stages; keep only the final one
	if event.get('stage') != 'ResponseComplete':
		return False

	ref = event.get('objectRef')
	if not ref:
		return False

	if ref.get('name') != instance:
		return False

	# Kind is optional. Audit logs use the plural lowercase resource name
	# (e.g. "mysqlclusters"), so compare loosely against what the user typed.
	if kind:
		resource = ref.get('resource', '').lower()
		k = kind.lower()
		if resource not in (k, k + 's', k + 'es'):
			return False

	return True


def show_audit(kind, instance, logfile):
	# Table style follows appresources.py: uppercase header, fixed-width columns
	fmt = "{:<28} {:<10} {:<6} {:<25} {:<25} {:<25}"
	print(fmt.format("TIME", "VERB", "CODE", "NAMESPACE", "RESOURCE", "USER"))

	rows = []
	with open(logfile) as f:
		for line in f:
			line = line.strip()
			if not line:
				continue
			try:
				event = json.loads(line)
			except ValueError:
				continue  # skip lines that aren't valid JSON

			if not matches(event, kind, instance):
				continue

			ref = event.get('objectRef', {})
			time = event.get('requestReceivedTimestamp', '')
			verb = event.get('verb', '')
			code = str(event.get('responseStatus', {}).get('code', ''))
			namespace = ref.get('namespace', '')
			resource = ref.get('resource', '')
			user = event.get('user', {}).get('username', '')
			rows.append((time, verb, code, namespace, resource, user))

	# The log is not guaranteed to be in time order. Timestamps are ISO 8601,
	# so sorting them as text sorts them chronologically.
	rows.sort(key=lambda r: r[0])
	for row in rows:
		print(fmt.format(*row))

if __name__ == '__main__':
	kind = sys.argv[1]
	instance = sys.argv[2]
	logfile = sys.argv[3]
	show_audit(kind, instance, logfile)