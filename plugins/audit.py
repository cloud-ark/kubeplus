import json
import subprocess
import sys

GROUP = "platformapi.kubeplus"
FMT = "{:<28} {:<10} {:<6} {:<25} {:<25} {:<25}"

def resolve_resource(selector, available):
    key = selector.lower()

    # An exact resource name from the audit log works offline.
    if key in available:
        return key

    # Last resort for irregular plurals: ask Kubernetes for the registered plural name.
    try:
        result = subprocess.run(
            ["kubectl", "--request-timeout=3s", "get", "--raw",
             f"/apis/{GROUP}/v1alpha1"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        for item in json.loads(result.stdout)["resources"]:
            if "/" not in item["name"] and item["kind"].lower() == key:
                return item["name"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        pass

    choices = ", ".join(sorted(available))
    raise ValueError(f"Cannot resolve '{selector}'. Use an exact resource name: {choices}")


def matches(event, instance, namespace):
    if not isinstance(event, dict) or event.get("stage") != "ResponseComplete":
        return False

    ref = event.get("objectRef") or {}
    if ref.get("apiGroup") != GROUP or not ref.get("resource"):
        return False
    if namespace and ref.get("namespace") != namespace:
        return False

    name = ref.get("name")
    if not name and event.get("verb") == "create":
        body = event.get("requestObject")
        if isinstance(body, dict):
            name = (body.get("metadata") or {}).get("name")

    return name == instance


def show_audit(kind, instance, logfile, namespace=""):
    rows = []

    with open(logfile, encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            if not matches(event, instance, namespace):
                continue

            ref = event["objectRef"]
            rows.append((
                event.get("requestReceivedTimestamp", ""),
                event.get("verb", ""),
                (event.get("responseStatus") or {}).get("code", ""),
                ref.get("namespace", ""),
                ref["resource"],
                (event.get("user") or {}).get("username", ""),
            ))

    if kind and rows:
        resource = resolve_resource(kind, {row[4] for row in rows})
        rows = [row for row in rows if row[4] == resource]

    # Check before printing so different applications never share one history.
    targets = {(row[3], row[4]) for row in rows}
    if len(targets) > 1:
        choices = ", ".join(f"{ns}/{res}" for ns, res in sorted(targets))
        raise ValueError(
            f"'{instance}' matches multiple targets: {choices}. "
            "Specify the resource and/or -n NAMESPACE."
        )

    if not rows:
        print(f"No matching actions found for '{instance}'.")
        print(f"If you expected results, check that API server auditing is enabled and "
              f"that its policy covers the {GROUP} API group.")
        return

    print(FMT.format("TIME", "VERB", "CODE", "NAMESPACE", "RESOURCE", "USER"))
    # Strip the UTC suffix so whole seconds sort before their fractional seconds.
    for row in sorted(rows, key=lambda item: item[0].rstrip("Z")):
        print(FMT.format(*row))


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit("Usage: audit.py KIND INSTANCE LOGFILE [NAMESPACE]")

    try:
        show_audit(*sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(f"kubectl audit: {error}")