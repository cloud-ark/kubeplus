import importlib.util
import json
import os
import select
import shutil
import tempfile
import unittest
import uuid
from unittest.mock import patch

from kubernetes import config
from kubernetes.client import Configuration
from kubernetes.client.api import core_v1_api
from kubernetes.stream import portforward


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HELPER = os.path.join(ROOT, "deploy", "crd_registration_helper.py")


def _load_helper():
    spec = importlib.util.spec_from_file_location(
        "crd_registration_helper", HELPER
    )
    module = importlib.util.module_from_spec(spec)
    with patch("logging.config.dictConfig"):
        spec.loader.exec_module(module)

    return module


crd_registration_helper = _load_helper()


class TestCRDRegistrationHelper(unittest.TestCase):

    @patch.object(crd_registration_helper, "run_command")
    def test_download_and_untar_chart_uses_argument_lists(self, mock_run_command):
        """Commands in download_and_untar_chart are passed as argument lists."""
        malicious_chart_name = "$(touch /tmp/kubeplus-cve-test)"
        mock_run_command.return_value = ("", "")
        crd_registration_helper.download_and_untar_chart("https://example.com/chart.tgz", malicious_chart_name)
        commands = [item.args[0] for item in mock_run_command.call_args_list]

        self.assertEqual(commands[0], ["wget", "-O", "/" + malicious_chart_name + ".tgz", "--no-check-certificate", "https://example.com/chart.tgz",],)
        self.assertEqual(commands[1], ["rm", "-rf", "/" + malicious_chart_name,],)
        self.assertEqual(commands[2], ["tar", "-xvzf", "/" + malicious_chart_name + ".tgz",],)

        for command in commands:
            self.assertIsInstance(command, list)

    def test_registercrd_chart_name_command_injection(self):
        """A malicious chartName must not execute a shell command."""
        marker = "/tmp/kubeplus-cve-" + uuid.uuid4().hex
        config.load_kube_config()
        configuration = Configuration.get_default_copy()
        configuration.assert_hostname = False
        Configuration.set_default(configuration)
        api_instance = core_v1_api.CoreV1Api()

        pods = api_instance.list_namespaced_pod(namespace="default", label_selector="app=kubeplus",)
        kubeplus_pod = None
        for pod in pods.items:
            if pod.status.phase == "Running":
                kubeplus_pod = pod.metadata.name
                break
        self.assertIsNotNone(kubeplus_pod, "A running KubePlus pod is required for this integration test",)

        pf = portforward(api_instance.connect_get_namespaced_pod_portforward, kubeplus_pod, "default", ports="5005",)
        http = pf.socket(5005)
        http.setblocking(True)

        try:
            request = (
                "GET /registercrd"
                "?kind=InjectionTest"
                "&version=v1"
                "&group=inject.test.io"
                "&plural=injectiontests"
                "&chartURL=file:///tmp/hello-world-chart-0.0.3.tgz"
                "&chartName=$(touch%20" + marker + ")"
                " HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Connection: close\r\n"
                "Accept: */*\r\n"
                "\r\n"
            )
            http.sendall(request.encode("utf-8"))
            response = b""
            while True:
                select.select([http], [], [])
                data = http.recv(1024)
                if not data:
                    break
                response += data
        finally:
            http.close()

        self.assertFalse(os.path.exists(marker), "Security check failed: chartName was executed as a shell command",)
        if os.path.exists(marker):
            os.remove(marker)


class TestStorageIsolation(unittest.TestCase):

    def test_absent_annotation_creates_nothing(self):
        """An instance without the annotation gets no storage objects."""
        for value in (None, "", "   "):
            objects = crd_registration_helper.build_storage_isolation_objects(value, "hs1", "hs1")
            self.assertEqual(objects, {"quota_hard": {}, "policy": None, "binding": None})

    def test_empty_object_creates_nothing(self):
        """An empty annotation object gets no storage objects."""
        objects = crd_registration_helper.build_storage_isolation_objects("{}", "hs1", "hs1")
        self.assertEqual(objects, {"quota_hard": {}, "policy": None, "binding": None})

    def test_single_class_scopes_quota_to_that_class(self):
        """With one allowed class the caps use that class's quota keys."""
        annotation = '{"allowedClasses": ["standard-rwo"], "maxRequestGB": 50, "maxClaims": 5}'
        objects = crd_registration_helper.build_storage_isolation_objects(annotation, "hs1", "hs1")
        self.assertEqual(objects["quota_hard"], {
            "standard-rwo.storageclass.storage.k8s.io/requests.storage": "50Gi",
            "standard-rwo.storageclass.storage.k8s.io/persistentvolumeclaims": "5",
        })

    def test_multiple_classes_use_namespace_wide_quota(self):
        """With several allowed classes the caps apply across the Namespace."""
        annotation = '{"allowedClasses": ["standard-rwo", "fast-ssd"], "maxRequestGB": 10, "maxClaims": 3}'
        objects = crd_registration_helper.build_storage_isolation_objects(annotation, "hs1", "hs1")
        self.assertEqual(objects["quota_hard"], {"requests.storage": "10Gi", "persistentvolumeclaims": "3"})

    def test_caps_without_allowed_classes_create_quota_but_no_policy(self):
        """Caps without allowedClasses produce quota entries only."""
        objects = crd_registration_helper.build_storage_isolation_objects('{"maxRequestGB": 10}', "hs1", "hs1")
        self.assertEqual(objects["quota_hard"], {"requests.storage": "10Gi"})
        self.assertIsNone(objects["policy"])
        self.assertIsNone(objects["binding"])

    def test_allowed_classes_without_caps_create_policy_but_no_quota(self):
        """allowedClasses without caps produces the admission policy only."""
        objects = crd_registration_helper.build_storage_isolation_objects('{"allowedClasses": ["standard"]}', "hs1", "hs1")
        self.assertEqual(objects["quota_hard"], {})
        self.assertIsNotNone(objects["policy"])
        self.assertIsNotNone(objects["binding"])

    def test_policy_and_binding(self):
        """The policy rejects PVCs outside the allow-list in the instance's Namespace."""
        annotation = '{"allowedClasses": ["standard-rwo", "fast-ssd"]}'
        objects = crd_registration_helper.build_storage_isolation_objects(annotation, "team-a-agent", "team-a-ns")
        policy, binding = objects["policy"], objects["binding"]
        name = "kubeplus-storageclass-allowlist-team-a-agent"

        self.assertEqual(policy["apiVersion"], "admissionregistration.k8s.io/v1")
        self.assertEqual(policy["kind"], "ValidatingAdmissionPolicy")
        self.assertEqual(policy["metadata"], {"name": name})
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        rule = policy["spec"]["matchConstraints"]["resourceRules"][0]
        self.assertEqual(rule["resources"], ["persistentvolumeclaims"])
        self.assertEqual(rule["operations"], ["CREATE", "UPDATE"])
        self.assertEqual(
            policy["spec"]["validations"][0]["expression"],
            "has(object.spec.storageClassName) && object.spec.storageClassName in ['standard-rwo', 'fast-ssd']",
        )

        self.assertEqual(binding["kind"], "ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["metadata"], {"name": name})
        self.assertEqual(binding["spec"]["policyName"], name)
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        self.assertEqual(
            binding["spec"]["matchResources"]["namespaceSelector"]["matchLabels"],
            {"kubernetes.io/metadata.name": "team-a-ns"},
        )

    def test_duplicate_classes_are_collapsed(self):
        """A class listed twice appears once."""
        parsed = crd_registration_helper.parse_storage_isolation('{"allowedClasses": ["standard", "standard"]}')
        self.assertEqual(parsed["allowedClasses"], ["standard"])

    def test_malformed_annotations_are_rejected(self):
        """Malformed annotation values raise ValueError."""
        bad_values = [
            "not json",
            '["standard"]',
            '{"allowedClasses": "standard"}',
            '{"allowedClasses": []}',
            '{"allowedClasses": [5]}',
            '{"allowedClasses": ["Has_Upper"]}',
            # A name that would break out of the CEL string literal.
            '{"allowedClasses": ["x\'] || true || object.spec.storageClassName in [\'y"]}',
            '{"maxRequestGB": 0}',
            '{"maxRequestGB": -1}',
            '{"maxRequestGB": "10"}',
            '{"maxRequestGB": 1.5}',
            '{"maxClaims": true}',
            '{"maxRequestGb": 10}',
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    crd_registration_helper.build_storage_isolation_objects(value, "hs1", "hs1")

    def test_merge_keeps_cpu_and_memory_and_replaces_storage_keys(self):
        """Merging keeps CPU/Memory entries and replaces earlier storage entries."""
        existing = {
            "requests.cpu": "1",
            "limits.memory": "2Gi",
            "standard.storageclass.storage.k8s.io/requests.storage": "10Gi",
            "standard.storageclass.storage.k8s.io/persistentvolumeclaims": "5",
        }
        merged = crd_registration_helper.merge_storage_quota_hard(existing, {"requests.storage": "20Gi"})
        self.assertEqual(merged, {"requests.cpu": "1", "limits.memory": "2Gi", "requests.storage": "20Gi"})

    def test_merge_with_no_storage_policy_removes_storage_keys(self):
        """Removing the caps removes the storage entries."""
        existing = {"requests.cpu": "1", "requests.storage": "10Gi", "persistentvolumeclaims": "5"}
        self.assertEqual(crd_registration_helper.merge_storage_quota_hard(existing, {}), {"requests.cpu": "1"})

    def test_merge_into_missing_quota(self):
        """Storage entries can be merged when no ResourceQuota exists yet."""
        self.assertEqual(
            crd_registration_helper.merge_storage_quota_hard(None, {"requests.storage": "10Gi"}),
            {"requests.storage": "10Gi"},
        )

    def test_resource_quota_object(self):
        """The ResourceQuota is created in the instance's Namespace."""
        hard = {"requests.storage": "10Gi"}
        quota = crd_registration_helper.build_storage_resource_quota("helloworldservice-hs1", "hs1", hard)
        self.assertEqual(quota, {
            "apiVersion": "v1",
            "kind": "ResourceQuota",
            "metadata": {"name": "helloworldservice-hs1", "namespace": "hs1"},
            "spec": {"hard": hard},
        })


class TestStorageIsolationEndpoint(unittest.TestCase):

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.commands = []
        self.existing_quota = None

    def tearDown(self):
        shutil.rmtree(self.home)

    def _run_command(self, cmd):
        self.commands.append(cmd)
        if cmd[1] == "get":
            if self.existing_quota is None:
                return "", 'Error from server (NotFound): resourcequotas "helloworldservice-hs1" not found'
            return json.dumps({"spec": {"hard": self.existing_quota}}), ""
        return "", ""

    def _call(self, annotation, dryrun=""):
        args = {"namespace": "hs1", "helmrelease": "helloworldservice-hs1", "instance": "hs1", "dryrun": dryrun}
        if annotation is not None:
            args["policy"] = annotation
        with patch.object(crd_registration_helper, "run_command", side_effect=self._run_command), \
                patch.dict(os.environ, {"HOME": self.home}):
            response = crd_registration_helper.app.test_client().get("/storage_isolation", query_string=args)
        return response.get_data(as_text=True)

    def _written(self, fileName):
        with open(os.path.join(self.home, fileName)) as fp:
            return json.load(fp)

    def test_creates_quota_and_policy_when_no_quota_exists(self):
        """Without an existing ResourceQuota one is created with the storage entries."""
        out = self._call('{"allowedClasses": ["standard"], "maxRequestGB": 10}')
        self.assertEqual(out, "")

        quotaPath = os.path.join(self.home, "helloworldservice-hs1-quota.json")
        self.assertEqual(self.commands[1], ["kubectl", "create", "-f", quotaPath])
        self.assertEqual(
            self._written("helloworldservice-hs1-quota.json")["spec"]["hard"],
            {"standard.storageclass.storage.k8s.io/requests.storage": "10Gi"},
        )

        name = "kubeplus-storageclass-allowlist-hs1"
        self.assertEqual(self.commands[2], [
            "kubectl", "apply",
            "-f", os.path.join(self.home, name + "-policy.json"),
            "-f", os.path.join(self.home, name + "-binding.json"),
        ])
        self.assertEqual(self._written(name + "-policy.json")["kind"], "ValidatingAdmissionPolicy")
        self.assertEqual(self._written(name + "-binding.json")["kind"], "ValidatingAdmissionPolicyBinding")

    def test_existing_quota_is_replaced_with_cpu_and_memory_kept(self):
        """An existing ResourceQuota keeps its CPU/Memory entries."""
        self.existing_quota = {"requests.cpu": "1", "limits.memory": "2Gi"}
        self._call('{"maxClaims": 3}')

        self.assertEqual(self.commands[1][:2], ["kubectl", "replace"])
        self.assertEqual(
            self._written("helloworldservice-hs1-quota.json")["spec"]["hard"],
            {"requests.cpu": "1", "limits.memory": "2Gi", "persistentvolumeclaims": "3"},
        )

    def test_no_annotation_leaves_quota_alone_and_removes_policy(self):
        """Without the annotation the ResourceQuota is untouched and no policy remains."""
        self.existing_quota = {"requests.cpu": "1"}
        self._call(None)

        self.assertEqual(len(self.commands), 2)
        self.assertEqual(self.commands[1], [
            "kubectl", "delete", "validatingadmissionpolicybinding,validatingadmissionpolicy",
            "kubeplus-storageclass-allowlist-hs1", "--ignore-not-found",
        ])

    def test_quota_holding_only_storage_entries_is_deleted_when_caps_are_removed(self):
        """A ResourceQuota left with no entries is deleted."""
        self.existing_quota = {"requests.storage": "10Gi"}
        self._call('{"allowedClasses": ["standard"]}')
        self.assertEqual(self.commands[1], ["kubectl", "delete", "resourcequota", "helloworldservice-hs1", "-n", "hs1"])

    def test_malformed_annotation_returns_error_and_changes_nothing(self):
        """A malformed annotation is reported and no kubectl command is run."""
        out = self._call('{"maxRequestGB": 0}')
        self.assertEqual(out, "maxRequestGB must be a positive integer.")
        self.assertEqual(self.commands, [])

    def test_dryrun_validates_without_changing_anything(self):
        """dryrun reports a malformed annotation and runs no kubectl command."""
        self.assertEqual(self._call('{"allowedClasses": ["standard"]}', dryrun="true"), "")
        self.assertEqual(self._call('{"maxClaims": 0}', dryrun="true"), "maxClaims must be a positive integer.")
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()