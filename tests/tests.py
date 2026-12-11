import unittest
import sys
import json
import subprocess
import sys
import os
import yaml
import time
import string
import random
import pathlib
from kubernetes import config
from kubernetes.client import Configuration
from kubernetes.client.api import core_v1_api
from kubernetes.stream import portforward
import select
from bs4 import BeautifulSoup
from jinja2 import Template
from tempfile import NamedTemporaryFile

class TestKubePlus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_files = []

    @classmethod
    def tearDownClass(cls):
        for path in cls.tmp_files:
            pathlib.Path(path).unlink(missing_ok=True)

    @classmethod
    def run_command(cls, cmd):
        cmdOut = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True).communicate()
        out = cmdOut[0].decode('utf-8')
        err = cmdOut[1].decode('utf-8')
        show_output = os.getenv("KUBEPLUS_TEST_OUTPUT","")
        if show_output == "yes":
            print(cmd)
            print(out)
            print("---")
            print(err)
        return out, err

    @classmethod
    def _is_kubeplus_running(cls):
        cmd = 'kubectl get pods -A'
        out, err = TestKubePlus.run_command(cmd)
        for line in out.split("\n"):
            if 'kubeplus' in line and 'Running' in line:
                return True
        return False

    @classmethod
    def _is_kyverno_running(cls):
        cmd = 'kubectl get pods -A'
        out, err = TestKubePlus.run_command(cmd)
        for line in out.split("\n"):
            if 'kyverno' in line and 'Running' in line:
                return True
        return False

    @classmethod
    def _process_template(cls, file, name=None):
        if name is None:
            name = "kp-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        with open(file) as file_in, NamedTemporaryFile(mode='w+', suffix='.yaml', delete=False) as out:
            template = Template(file_in.read())
            out.write(template.render(name=name))
            file_path = out.name
            cls.tmp_files.append(file_path)
            return name, file_path

    @classmethod
    def setup_example_hello_world(cls, hs1_file, provider):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        if os.getenv("KUBEPLUS_HOME") == '':
            print("Skipping test as KUBEPLUS_HOME is not set.")
            return
        
        # upload chart -- sanity check
        cmd = "kubectl upload chart ../examples/multitenancy/hello-world/hello-world-chart-0.0.3.tgz %s" % provider
        TestKubePlus.run_command(cmd)
        # register HelloWorldService API
        cmd = "kubectl create -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=%s" % provider
        TestKubePlus.run_command(cmd)

        # check CRD installation
        crd = "helloworldservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return
        
        # create app instance
        cmd = f"kubectl create -f {hs1_file} --kubeconfig={provider}"
        out, err = TestKubePlus.run_command(cmd)
        time.sleep(10)

    def cleanup_example_hello_world(self, hs1_file, provider):
        cmd = f"kubectl delete -f {hs1_file} --kubeconfig={provider}"
        TestKubePlus.run_command(cmd)
        cmd = "kubectl delete -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=%s" % provider
        TestKubePlus.run_command(cmd)

    def test_consumer_cannot_create_deployment_in_another_namespace(self):
        """Consumers must not create deployments outside their own namespace."""
        out, err = TestKubePlus.run_command("kubectl get ns default")
        if "default" not in out or "unable to connect" in err.lower():
            self.skipTest("No cluster reachable for consumer RBAC test.")

        out, err = TestKubePlus.run_command("kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}'")
        api_server = out.strip().strip("'")
        if api_server == "":
            self.skipTest("Could not determine current cluster API server.")

        suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        ns1, ns2 = f"kp-ns1-{suffix}", f"kp-ns2-{suffix}"
        consumer1, consumer2 = f"kp-cons1-{suffix}", f"kp-cons2-{suffix}"
        script = pathlib.Path(__file__).resolve().parents[1] / "provider-kubeconfig.py"
        consumer2_kubeconfig = pathlib.Path.cwd() / (consumer2 + ".json")

        def skip_on_connection_error(err):
            lowered = err.lower()
            if "unable to connect to the server" in lowered or "i/o timeout" in lowered:
                self.skipTest("Skipping authz assertion due to transient API connectivity issue: " + err.strip())

        try:
            for namespace, consumer in ((ns1, consumer1), (ns2, consumer2)):
                cmd = f"{sys.executable} {script} create {namespace} -c {consumer} -s {api_server}"
                out, err = TestKubePlus.run_command(cmd)
                skip_on_connection_error(err)
                self.assertTrue(
                    pathlib.Path(consumer + ".json").exists(),
                    "Consumer kubeconfig should be created for %s; got out=%r err=%r"
                    % (consumer, out, err),
                )

            cmd = f"kubectl auth can-i create deployments.apps -n {ns2} --kubeconfig={consumer2_kubeconfig}"
            out, err = TestKubePlus.run_command(cmd)
            skip_on_connection_error(err)
            self.assertEqual(out.strip(), "yes")

            cmd = f"kubectl auth can-i create deployments.apps -n {ns1} --kubeconfig={consumer2_kubeconfig}"
            out, err = TestKubePlus.run_command(cmd)
            skip_on_connection_error(err)
            self.assertEqual(out.strip(), "no")
        finally:
            for namespace, consumer in ((ns1, consumer1), (ns2, consumer2)):
                TestKubePlus.run_command(f"{sys.executable} {script} delete {namespace} -c {consumer}")
                TestKubePlus.run_command(f"kubectl delete namespace {namespace} --ignore-not-found --wait=false")
                for file in pathlib.Path.cwd().glob(consumer + "*"):
                    file.unlink(missing_ok=True)

    def test_create_res_comp_for_chart_with_ns(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        cmd = "kubectl create -f wordpress-service-composition-chart-withns.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        # print("Out:" + out)
        # print("Err:" + err)
        self.assertTrue('Namespace object is not allowed in the chart' in err)

    def test_create_res_comp_with_incomplete_resource_quota(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        cmd = "kubectl create -f resource-quota/wordpress-service-composition-1.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        # print("Out:" + out)
        # print("Err:" + err)
        self.assertTrue(
            'If quota is specified, specify all four values: requests.cpu, requests.memory, limits.cpu, limits.memory' in err)

    def test_storage_isolation_annotation(self):
        provider = '../kubeplus-saas-provider.json'

        # The manifests in storage-isolation can also be used to try these steps manually.
        hs1_file = "storage-isolation/hs1.yaml"
        hs_plain_file = "storage-isolation/hs-plain.yaml"
        policy_cmd = "kubectl get validatingadmissionpolicy,validatingadmissionpolicybinding kubeplus-storageclass-allowlist-hs1 -o name --ignore-not-found"
        expression_cmd = "kubectl get validatingadmissionpolicy kubeplus-storageclass-allowlist-hs1 -o jsonpath='{.spec.validations[0].expression}'"
        quota_cmd = "kubectl get resourcequota helloworldservice-hs1 -n hs1 -o json"

        def apply_pvc(name, dryrun=""):
            return TestKubePlus.run_command(f"kubectl apply -f storage-isolation/{name}.yaml {dryrun}")

        def wait_for(run, check):
            for _ in range(30):
                out, err = run()
                if check(out, err):
                    break
                time.sleep(2)
            return out, err

        self.setup_example_hello_world(hs1_file, provider)

        try:
            # An instance with a malformed annotation is rejected
            out, err = TestKubePlus.run_command(f"kubectl create -f storage-isolation/hs-bad.yaml --kubeconfig={provider}")
            self.assertTrue("maxRequestGB must be a positive integer" in err)

            TestKubePlus.run_command(f"kubectl create -f {hs_plain_file} --kubeconfig={provider}")

            # ResourceQuota entries are scoped to the single allowed StorageClass
            out, err = wait_for(lambda: TestKubePlus.run_command(quota_cmd), lambda out, err: out != "")
            self.assertNotEqual(out, "", "ResourceQuota not created: " + err)
            hard = json.loads(out)["spec"]["hard"]
            self.assertEqual(hard["standard.storageclass.storage.k8s.io/requests.storage"], "10Gi")

            # A StorageClass outside the allow-list is rejected. A new policy takes a few seconds to be enforced.
            wait_for(lambda: apply_pvc("pvc-wrong-class", "--dry-run=server"), lambda out, err: "StorageClass not allowed" in err)
            out, err = apply_pvc("pvc-wrong-class")
            self.assertTrue("StorageClass not allowed for KubePlus instance hs1" in err)

            # A claim over maxRequestGB is rejected by the ResourceQuota
            out, err = apply_pvc("pvc-too-big")
            self.assertTrue("exceeded quota" in err)

            out, err = apply_pvc("pvc-ok")
            self.assertTrue("created" in out)

            # An instance without the annotation gets no ResourceQuota and no policy
            wait_for(lambda: TestKubePlus.run_command("kubectl get pods -n hs-plain"), lambda out, err: out != "")
            out, err = TestKubePlus.run_command("kubectl get resourcequota -n hs-plain -o name")
            self.assertEqual(out.strip(), "")
            out, err = TestKubePlus.run_command("kubectl get validatingadmissionpolicy kubeplus-storageclass-allowlist-hs-plain -o name --ignore-not-found")
            self.assertEqual(out.strip(), "")
            TestKubePlus.run_command(f"kubectl delete -f {hs_plain_file} --kubeconfig={provider}")

            # Only Provider can set or change the annotation; the default kubeconfig is not the Provider's.
            out, err = TestKubePlus.run_command(f"kubectl create -f {hs1_file}")
            self.assertTrue("annotation can only be set by Provider" in err)

            cmd = "kubectl annotate helloworldservice hs1 kubeplus.io/storage-isolation-"
            out, err = TestKubePlus.run_command(cmd)
            self.assertTrue("annotation can only be set by Provider" in err)

            # A change to the annotation by Provider is applied to the instance
            annotate = f"kubectl annotate --overwrite helloworldservice hs1 --kubeconfig={provider} kubeplus.io/storage-isolation"
            out, err = TestKubePlus.run_command(annotate + "='{\"maxRequestGB\": 0}'")
            self.assertTrue("maxRequestGB must be a positive integer" in err)

            # Adding a second allowed StorageClass updates the policy; the limits now apply to the namespace
            TestKubePlus.run_command(annotate + "='{\"allowedClasses\": [\"standard\", \"fast\"], \"maxRequestGB\": 10}'")
            out, err = wait_for(lambda: TestKubePlus.run_command(expression_cmd), lambda out, err: "'fast'" in out)
            self.assertTrue("['standard', 'fast']" in out)
            wait_for(lambda: apply_pvc("pvc-wrong-class", "--dry-run=server"), lambda out, err: "created" in out)
            out, err = apply_pvc("pvc-wrong-class")
            self.assertTrue("created" in out)
            out, err = TestKubePlus.run_command(quota_cmd)
            self.assertEqual(json.loads(out)["spec"]["hard"], {"requests.storage": "10Gi"})

            TestKubePlus.run_command(annotate + "='{\"allowedClasses\": [\"standard\"], \"maxRequestGB\": 20}'")
            out, err = wait_for(lambda: apply_pvc("pvc-too-big", "--dry-run=server"), lambda out, err: "created" in out)
            self.assertTrue("created" in out)

            # Removing the annotation removes the limits and the policy
            TestKubePlus.run_command(annotate + "-")
            out, err = wait_for(lambda: TestKubePlus.run_command(policy_cmd), lambda out, err: out.strip() == "")
            self.assertEqual(out.strip(), "")
            out, err = wait_for(lambda: TestKubePlus.run_command(quota_cmd), lambda out, err: "NotFound" in err)
            self.assertTrue("NotFound" in err)
        finally:
            TestKubePlus.run_command(f"kubectl delete -f {hs_plain_file} --kubeconfig={provider} --ignore-not-found")
            self.cleanup_example_hello_world(hs1_file, provider)

        # The policy and binding are cluster-scoped; they are removed with the instance.
        out, err = wait_for(lambda: TestKubePlus.run_command(policy_cmd), lambda out, err: out.strip() == "")
        self.assertEqual(out.strip(), "")

    def test_license_plugin(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        _, hs1_file = TestKubePlus._process_template("template-manifests/hello-world-hs1.yaml")
        _, hs2_file = TestKubePlus._process_template("template-manifests/hello-world-hs2.yaml")

        kubeplus_home = os.getenv("KUBEPLUS_HOME")
        path = os.getenv("PATH")
        if kubeplus_home == '':
            print("Skipping the test as KUBEPLUS_HOME is not set.")
            return

        cmd = "kubectl upload chart ../examples/multitenancy/hello-world/hello-world-chart-0.0.3.tgz ../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        cmd = "kubectl create -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)

        crd = "helloworldservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return

        # Test with license that restricts number of instances (1)
        cmd = "kubectl license create HelloWorldService license.txt -n 1  -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        cmd = f"kubectl create -f {hs1_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        # Second instance creation should be denied
        cmd = f"kubectl create -f {hs2_file} --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        self.assertTrue("Allowed number of instances reached" in err)
        cmd = "kubectl license delete HelloWorldService -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        # Test with expired license
        cmd = "kubectl license create HelloWorldService license.txt -e 01/01/2024 -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        cmd = f"kubectl create -f {hs2_file} --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        self.assertTrue("License expired (expiry date):01/01/2024" in err)
        cmd = "kubectl license delete HelloWorldService -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        # Test with expired license and restriction on number of instances
        cmd = "kubectl license create HelloWorldService license.txt -n 1 -e 01/01/2024 -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        cmd = f"kubectl create -f {hs2_file} --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        self.assertTrue("License expired (expiry date):01/01/2024" in err)
        self.assertTrue("Allowed number of instances reached" in err)
        cmd = "kubectl license delete HelloWorldService -k ../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        
        # cleanup
        cmd = "kubectl delete -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)


    def test_application_update(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        hs1_name, hs1_file = TestKubePlus._process_template("template-manifests/hello-world-hs1.yaml")
        _, hs_replicas_file = TestKubePlus._process_template("template-manifests/hello-world-hs1-replicas-2.yaml", name=hs1_name)

        kubeplus_home = os.getenv("KUBEPLUS_HOME")
        # print("KubePlus home:" + kubeplus_home)
        path = os.getenv("PATH")
        # print("Path:" + path)
        if kubeplus_home == '':
            print("Skipping the test as KUBEPLUS_HOME is not set.")
            return

        cmd = "kubectl upload chart ../examples/multitenancy/hello-world/hello-world-chart-0.0.3.tgz ../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        cmd = "kubectl create -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)

        crd = "helloworldservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return

        cmd = f"kubectl apply -f {hs1_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        all_running = False
        cmd = f"kubectl get pods -n {hs1_name}"

        target_pod_count = 1
        pods, count, all_running = TestKubePlus._check_pod_status(cmd, target_pod_count)
        if count == target_pod_count:
            self.assertTrue(True)
        else:
            self.assertTrue(False)

        time.sleep(10)
        cmd = f"kubectl replace -f {hs_replicas_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        all_running = False
        cmd = f"kubectl get pods -n {hs1_name}"

        target_pod_count = 2
        pods, count, all_running = TestKubePlus._check_pod_status(cmd, target_pod_count)
        if count == target_pod_count:
            self.assertTrue(True)
        else:
            self.assertTrue(False)

        time.sleep(10)
        cmd = f"kubectl delete -f {hs_replicas_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        cmd = "kubectl delete -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)

    @unittest.skip("Skipping application upgrade test")
    def test_application_upgrade(self):

        # assume appropriate plugins installation and PATH update

        # helper methods

        # from kubernetes python client example -- pod_portforward.py
        def make_http_request(port):
            http = pf.socket(port)
            http.setblocking(True)
            http.sendall(b'GET /users HTTP/1.1\r\n')
            http.sendall(b'Host: 127.0.0.1\r\n')
            http.sendall(b'Connection: close\r\n')
            http.sendall(b'Accept: */*\r\n')
            http.sendall(b'\r\n')
            response = b''
            while True:
                select.select([http], [], [])
                data = http.recv(1024)
                if not data:
                    break
                response += data
            http.close()
            
            error = pf.error(port)
            if error is None:
                print("No port forward errors on port %d." % port)
            else:
                print(f"Port {port} has the following error: {error}")
            http.close()
            return response.decode('utf-8')
        
        # get number of users from HTML response
        def count_users(response):
            num_users = 0
            if "No users" not in response:
                soup = BeautifulSoup(response, 'lxml')
                td_tags = soup.find_all('td')
                for td in td_tags:
                    users = td.get_text(strip=True)
                    for _ in users.split(" "):
                        num_users += 1
            return num_users

        def cleanup():
            cmd = 'kubectl delete -f ./application-upgrade/resource-composition-localchart.yaml --kubeconfig=./application-upgrade/provider.conf'
            TestKubePlus.run_command(cmd)

            # restore chart
            data = None
            with open('./application-upgrade/resource-composition-localchart.yaml', 'r') as f:
                data = yaml.safe_load(f)
        
            data['spec']['newResource']['chartURL'] = 'file:///resource-composition-0.0.1.tgz'

            with open('./application-upgrade/resource-composition-localchart.yaml', 'w') as f:   
                yaml.safe_dump(data, f, default_flow_style=False)

        # preliminary checks
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        if os.getenv("KUBEPLUS_HOME") == '':
            print("Skipping test as KUBEPLUS_HOME is not set.")
            return
        
        # add Kubeplus provider
        cmd = "cp ../kubeplus-saas-provider.json ./application-upgrade/provider.conf"
        TestKubePlus.run_command(cmd)

        # chart uploads
        cmd = "kubectl upload chart ./application-upgrade/resource-composition-0.0.1.tgz ./application-upgrade/provider.conf"
        TestKubePlus.run_command(cmd)
        cmd = "kubectl upload chart ./application-upgrade/resource-composition-0.0.2.tgz ./application-upgrade/provider.conf"
        TestKubePlus.run_command(cmd)

        # create API
        namespace, tenant_file = TestKubePlus._process_template("application-upgrade/tenant1.yaml")
        cmd = "kubectl create -f application-upgrade/resource-composition-localchart.yaml --kubeconfig=./application-upgrade/provider.conf"
        TestKubePlus.run_command(cmd)

        # CRDs check
        crd = "webappservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return

        # create app instance
        cmd = f"kubectl create -f {tenant_file} --kubeconfig=./application-upgrade/provider.conf"
        out, err = TestKubePlus.run_command(cmd)

        port = 5000

        # let the app pods come up
        wait_time = 60
        time.sleep(wait_time)

        # grab name of deployed pod
        cmd = "kubectl get pods -n %s" % namespace
        out, err = TestKubePlus.run_command(cmd)
        name = None
        for line in out.split("\n"):
            if "web-app" in line:
                parts = line.split(" ")
                for part in parts:
                    if "web-app" in part:
                        name = part.strip()
                break

        if name == None:
            print("Pod did not come up even after waiting " + str(wait_time) + " seconds.")
            print("Skipping rest of the test.")
            cmd = f"kubectl label WebAppService {namespace} delete=true"
            TestKubePlus.run_command(cmd)
            cmd = f"kubectl delete -f {tenant_file} --kubeconfig=./application-upgrade/provider.conf"
            TestKubePlus.run_command(cmd)
            cleanup()
            return

        # port forwarding
        # CLI: kubectl port-forward pod-name -n bwa-tenant1 5000:5000
        config.load_kube_config()
        c = Configuration.get_default_copy()
        c.assert_hostname = False
        Configuration.set_default(c)
        api_instance = core_v1_api.CoreV1Api()

        
        # https://github.com/kubernetes-client/python/blob/master/examples/pod_portforward.py
        pf = portforward(api_instance.connect_get_namespaced_pod_portforward,
                         name,
                         namespace,
                         ports=str(port))

        response = make_http_request(port).strip(" ")
        num_users_first = count_users(response)
        
        # upgrade to version 2
        data = None
        with open('./application-upgrade/resource-composition-localchart.yaml', 'r') as f:
            data = yaml.safe_load(f)
        
        data['spec']['newResource']['chartURL'] = 'file:///resource-composition-0.0.2.tgz'

        with open('./application-upgrade/resource-composition-localchart.yaml', 'w') as f:   
            yaml.safe_dump(data, f, default_flow_style=False)

        cmd = 'kubectl apply -f ./application-upgrade/resource-composition-localchart.yaml --kubeconfig=./application-upgrade/provider.conf'
        out, err = TestKubePlus.run_command(cmd)

        # sleep to let the pods run
        time.sleep(60)

        # grab name of deployed pod
        cmd = "kubectl get pods -n %s" % namespace
        out, err = TestKubePlus.run_command(cmd)
        name = None
        for line in out.split("\n"):
            if "web-app" in line:
                parts = line.split(" ")
                for part in parts:
                    if "web-app" in part:
                        name = part.strip()

        # check data at port after upgrade -- should be more users 
        pf = portforward(api_instance.connect_get_namespaced_pod_portforward,
                         name,
                         namespace,
                         ports=str(port))
        
        response = make_http_request(port).strip(" ")
        num_users_second = count_users(response)

        cleanup()
        
        # check if upgrade worked
        self.assertTrue(num_users_second > num_users_first)
        
    @classmethod
    def _check_pod_status(cls, cmd, num_of_pods):
        all_running = False
        pods = []
        timer = 0

        while not all_running and timer < 120:
            count = 0
            out, err = TestKubePlus.run_command(cmd)
            for line in out.split("\n"):
                if 'Running' in line or 'Pending' in line or 'ContainerCreating' in line:
                    count = count + 1
                if 'NAME' not in line:
                    parts = line.split(" ")
                    pod = parts[0].strip()
                    if pod != '' and pod not in pods:
                        pods.append(pod)
            if count == num_of_pods:
                all_running = True
                break

            timer = timer + 1
            time.sleep(3)

        return pods, count, all_running

    @classmethod
    def _check_crd_installed(cls, crd):
        installed = False
        cmd = "kubectl get crds"
        timer = 0
        while not installed and timer < 120:
            out, err = TestKubePlus.run_command(cmd)
            if crd in out:
                installed = True
            else:
                time.sleep(1)
                timer = timer + 1
        return installed

    def test_force_delete_application(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        tenant_name, tenant_file = TestKubePlus._process_template("tenant1.yaml")

        create_ns = f"kubectl create ns {tenant_name}"
        TestKubePlus.run_command(create_ns)

        cmd1 = "kubectl create -f wordpress-service-composition-chart-nopodpolicies.yaml --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd1)

        crd = "wordpressservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return

        cmd = f"kubectl create -f {tenant_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        cmd = f"kubectl label WordpressService {tenant_name} delete=true"
        TestKubePlus.run_command(cmd)

        cmd = f"kubectl delete -f {tenant_file} --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        self.assertTrue(err == "")

        cmd = "kubectl delete -f wordpress-service-composition-chart-nopodpolicies.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        self.assertTrue(err == "")

        clean_up = f"kubectl delete ns {tenant_name}"
        TestKubePlus.run_command(clean_up)

    def test_res_comp_with_no_podpolicies(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        tenant_name, tenant_file = TestKubePlus._process_template("tenant1.yaml")

        cmd = "kubectl create -f wordpress-service-composition-chart-nopodpolicies.yaml --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)
        crd = "wordpressservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return

        cmd = f"kubectl create -f {tenant_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        all_running = False
        cmd = f"kubectl get pods -n {tenant_name}"

        target_pod_count = 2
        pods, count, all_running = TestKubePlus._check_pod_status(cmd, target_pod_count)

        if count < target_pod_count:
            print("Application Pod not started..")
        else:
            # print(pods)
            # Check container configs
            for pod in pods:
                cmd = "kubectl get pod " + pod + f" -n {tenant_name} -o json "
                out, err = TestKubePlus.run_command(cmd)
                json_obj = json.loads(out)
                # print(json_obj)
                # print(json_obj['spec']['containers'][0])
                resources = json_obj['spec']['containers'][0]['resources']
                if not resources:
                    self.assertTrue(True)
                else:
                    self.assertTrue(False)

        # clean up
        # wait and then clean up
        time.sleep(30)
        cmd = f"kubectl delete -f {tenant_file} --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        cmd = "kubectl delete -f wordpress-service-composition-chart-nopodpolicies.yaml --kubeconfig=../kubeplus-saas-provider.json"
        TestKubePlus.run_command(cmd)

        removed = False
        cmd = "kubectl get crds"
        timer = 0
        while not removed and timer < 60:
            timer = timer + 1
            out, err = TestKubePlus.run_command(cmd)
            if 'wordpressservices.platformapi.kubeplus' not in out:
                removed = True
            else:
                time.sleep(1)
    
    def test_appstatus_plugin(self):
        provider = '../kubeplus-saas-provider.json'

        hs1_name, hs1_file = TestKubePlus._process_template("template-manifests/hello-world-hs1.yaml")
        
        self.setup_example_hello_world(hs1_file, provider)
        # test plugin
        cmd = f"kubectl appstatus HelloWorldService {hs1_name} -k {provider}"
        out, err = TestKubePlus.run_command(cmd)
        
        if err != '':
            print("Something went wrong with the plugin.")
            print(err)
            self.cleanup_example_hello_world(hs1_file, provider)
            sys.exit(1)
       
        print("Output of kubectl appstatus")
        print(out)
        print("---")
        print(err)
        # asserts
        # Commenting out asserts as sometimes 10 seconds of sleeping is still not enough for the app deployment (Helm release) to be created.
        # Instead, printing the output (and the error) above.
        #lines = out.split('\n')
        #self.assertTrue('Deployed' in lines[1])
        #self.assertTrue('Running' in lines[2] or 'Pending' in lines[2] or 'ContainerCreating' in lines[2])

        self.cleanup_example_hello_world(hs1_file, provider)

    def test_appresources_plugin(self):
        provider = '../kubeplus-saas-provider.json'
        hs1_name, hs1_file = TestKubePlus._process_template("template-manifests/hello-world-hs1.yaml")

        self.setup_example_hello_world(hs1_file, provider)

        cmd = f"kubectl appresources HelloWorldService {hs1_name} -k {provider}"
        out, err = TestKubePlus.run_command(cmd)

        if err != '':
            print("An error occurred when running the plugin.")
            print(err)
            sys.exit(1)
        
        # there should be HelloWorldService hs1, Service, Deployment, and Pod in 2, 3, and 4
        lines = out.split('\n')
        service = lines[2].split()
        deployment = lines[3].split()
        pod = lines[4].split()

        self.assertTrue(service[1] == 'Service' and 'helloworldservice' in service[2])
        self.assertTrue(deployment[1] == 'Deployment' and 'helloworldservice' in deployment[2])
        self.assertTrue(pod[1] == 'Pod' and 'helloworldservice' in pod[2])
        
        self.cleanup_example_hello_world(hs1_file, provider)

    # TODO: Add tests for
    # kubectl connections
    # kubectl appurl
    # kubectl applogs

    def test_metrics(self):
        provider = '../kubeplus-saas-provider.json'
        hs1_name, hs1_file = TestKubePlus._process_template("template-manifests/hello-world-hs1.yaml")

        def cleanup():
            cmd = f"kubectl delete -f {hs1_file} --kubeconfig={provider}"
            TestKubePlus.run_command(cmd)
            cmd = f"kubectl delete -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig={provider}"
            TestKubePlus.run_command(cmd)

        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        if os.getenv("KUBEPLUS_HOME") == '':
            print("Skipping test as KUBEPLUS_HOME is not set.")
            return

        # register HelloWorldService API
        cmd = "kubectl upload chart ../examples/multitenancy/hello-world/hello-world-chart-0.0.3.tgz %s" % provider
        out, err = TestKubePlus.run_command(cmd)
        cmd = f"kubectl create -f ../examples/multitenancy/hello-world/hello-world-service-composition-localchart.yaml --kubeconfig={provider}"
        out, err = TestKubePlus.run_command(cmd)

        # check CRD installation
        crd = "helloworldservices.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return
        
        # create app instance
        cmd = f"kubectl create -f {hs1_file} --kubeconfig={provider}"
        out, err = TestKubePlus.run_command(cmd)

        time.sleep(10)

        # test plugin
        cmd = f"kubectl metrics HelloWorldService {hs1_name} -k {provider} -o json"
        out, err = TestKubePlus.run_command(cmd)
        
        if err != '':
            print("FAIL: Something went wrong with the plugin.")
            print(err)
            cleanup()
            sys.exit(1)

        if out == '':
            print("FAIL: No output produced by kubectl metrics.")
            print(err)
            cleanup()
            sys.exit(1)

        print("Output of kubectl metrics:")
        print(out)

        json_string = json.loads(out)
        required_fields =  ["pods", "cpu", "storage", "memory", "networkReceiveBytes", "networkTransmitBytes"]
        for field in required_fields:
            if field not in json_string:
                print(f"FAIL: The required field '{field}' does not exist in the metrics JSON output.")
                cleanup()
                sys.exit(1)

        print("PASS: test_metrics")
        print("---")
        print(err)
        cleanup()


    @unittest.skip("Skipping custom metrics test")
    def test_metrics_custom(self):
        provider = '../kubeplus-saas-provider.json'

        hs1_name, hs1_file = TestKubePlus._process_template("template-manifests/appmetrics-custom-hs1.yaml")
        
        def cleanup():
            cmd = f"kubectl delete -f {hs1_file} --kubeconfig={provider}"
            TestKubePlus.run_command(cmd)
            cmd = f"kubectl delete -f ../examples/managed-service/appmetrics/custom-hello-world/custom-hello-world-app-composition.yaml --kubeconfig={provider}"
            TestKubePlus.run_command(cmd)

        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        if os.getenv("KUBEPLUS_HOME") == '':
            print("Skipping test as KUBEPLUS_HOME is not set.")
            return
        

        # Build application docker image
        cmd = "chmod +x ../examples/managed-service/appmetrics/custom-hello-world/build.sh"
        out, err = TestKubePlus.run_command(cmd)
        cmd = "../examples/managed-service/appmetrics/custom-hello-world/build.sh"
        out, err = TestKubePlus.run_command(cmd)
        cmd = "docker images"
        out, err = TestKubePlus.run_command(cmd)
        if "custom-hello-world-app" not in out:
            print("Docker image not found (custom-hello-world-app:latest).")
            return

        # register CustomHelloWorldService API
        cmd = "kubectl upload chart ../examples/managed-service/appmetrics/custom-hello-world/custom-hello-chart-0.0.1.tgz %s" % provider
        out, err = TestKubePlus.run_command(cmd)
        cmd = f"kubectl create -f ../examples/managed-service/appmetrics/custom-hello-world/custom-hello-world-app-composition.yaml --kubeconfig={provider}"
        out, err = TestKubePlus.run_command(cmd)

        # check CRD installation
        crd = "customhelloworldapps.platformapi.kubeplus"
        crd_installed = TestKubePlus._check_crd_installed(crd)
        if not crd_installed:
            print("CRD " + crd + " not installed. Exiting this test.")
            return
        
        # create app instance
        cmd = f"kubectl create -f {hs1_file} --kubeconfig={provider}"
        out, err = TestKubePlus.run_command(cmd)

        time.sleep(10)

        # test plugin
        cmd = f"kubectl metrics CustomHelloWorldApp {hs1_name} -k {provider} -o json"
        out, err = TestKubePlus.run_command(cmd)
        
        if err != '':
            print("FAIL: Something went wrong with the plugin.")
            print(err)
            cleanup()
            sys.exit(1)

        if out == '':
            print("FAIL: No output produced by kubectl metrics.")
            print(err)
            cleanup()
            sys.exit(1)

        print("Output of kubectl metrics:")
        print(out)

        json_string = json.loads(out)
        required_fields =  ["pods", "cpu", "storage", "memory", "networkReceiveBytes", "networkTransmitBytes"]
        for field in required_fields:
            if field not in json_string:
                print(f"FAIL: The required field '{field}' does not exist in the metrics JSON output.")
                cleanup()
                sys.exit(1)

        custom_fields = ["hello_requests_total", "bye_requests_total"]
        for field in custom_fields:
            if field not in json_string:
                print(f"FAIL: The custom field '{field}' does not exist in the metrics JSON output.")
                cleanup()
                sys.exit(1)

        print("PASS: test_metrics_custom")
        print("---")
        print(err)
        cleanup()


    @unittest.skip("Skipping CLI test")
    def test_kubeplus_cli(self):
        kubeplus_home = os.getenv("KUBEPLUS_HOME")
        print("KubePlus home:" + kubeplus_home)
        path = os.getenv("PATH")
        print("Path:" + path)

        instance = ""
        kind = "wp"
        ns = "default"
        kubeplus_saas_provider = "../kubeplus-saas-provider.json"
        cmdsuffix = kind + " " + instance + " " + ns + " -k " + kubeplus_saas_provider
        cmd = "kubectl connections " + cmdsuffix

    @unittest.skip("Skipping Kyverno integration test")
    def test_kyverno_policies(self):
        if not TestKubePlus._is_kubeplus_running():
            print("KubePlus is not running. Deploy KubePlus and then run tests")
            sys.exit(0)

        if not TestKubePlus._is_kyverno_running():
            print("Kyverno is not running. Deploy Kyverno and then run this test.")
            sys.exit(0)

        cmd = "kubectl create -f block-stale-images.yaml"
        TestKubePlus.run_command(cmd)

        cmd = "kubectl create -f resource-quota/wordpress-service-composition.yaml --kubeconfig=../kubeplus-saas-provider.json"
        out, err = TestKubePlus.run_command(cmd)
        # print("Out:" + out)
        # print("Err:" + err)

        for line in err.split("\n"):
            if 'block-stale-images' in line.strip():
                self.assertTrue(True)
                cmd = "kubectl delete -f block-stale-images.yaml"
                TestKubePlus.run_command(cmd)
                return
        self.assertTrue(False)


if __name__ == '__main__':
    unittest.main()
