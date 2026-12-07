import json
import time
import math
import os
import requests
import base64
import yaml
from collections import defaultdict
import uuid
from typing import Union
import logging

import tarfile
import glob
from kubernetes import config, client, utils, dynamic
from fastapi import HTTPException
from prometheus_client.parser import text_string_to_metric_families

from kube_watcher.utils import (
    create_flow_deployment_yaml,
    create_agent_builder_deployment_yaml,
    cast_resource_value,
    parse_resource_value,
    force_serialisation,
    extract_longhorn_metric_from_prometheus,
    HelmClient,
    sanitize_kubernetes_name
)
from kube_watcher.envs import (
    LONGHORN_MANAGER_ENDPOINT,
    TEMPLATE_CATEGORY_LABEL,
    TEMPLATE_TYPE_LABEL
)


logger = logging.getLogger(__name__)

class KubeAPI():
    def __init__(self, in_cluster=False):
        self.in_cluster = in_cluster
        if self.in_cluster:
            config.load_incluster_config()
        else:
            # Only works if this script is run by K8s as a POD
            config.load_kube_config()
        self.core_api = client.CoreV1Api()

    def _extract_resources(self, fn, node_names=None, aggregate=True):
        """Generalisation to extract values in dict form"""
        #nodes = self.core_api.list_node()
        response = self.core_api.list_node(_preload_content=False)
        nodes = json.loads(response.data)
        if aggregate:
            data = {"online": defaultdict(int), "total": defaultdict(int)}
            def _add_value(data, node, status):
                if status:
                    data["online"]["n_nodes"] += 1
                    parse_resource_value(resources=fn(node), out_data_dict=data["online"])

                data["total"]["n_nodes"] += 1
                parse_resource_value(resources=fn(node), out_data_dict=data["total"])
        else:
            data = {
                node.get("metadata", {}).get("name"): {"online": defaultdict(int), "total": defaultdict(int)}
                for node in nodes.get("items", [])
            }
            def _add_value(data, node, status):
                if status:
                    data[node.get("metadata", {}).get("name")]["online"]["n_nodes"] += 1
                    parse_resource_value(resources=fn(node), out_data_dict=data[node.get("metadata", {}).get("name")]["online"])

                data[node.get("metadata", {}).get("name")]["total"]["n_nodes"] += 1
                parse_resource_value(resources=fn(node), out_data_dict=data[node.get("metadata", {}).get("name")]["total"])
        
        for node in nodes.get("items", []):
            if node_names is not None and node.get("metadata", {}).get("name") not in node_names:
                continue
            status = True if self.extract_node_readiness(node).get("status") == "True" else False
            _add_value(data=data, node=node, status=status)
        return data
    
    
    def extract_node_readiness(self, node):
        """Extract the readiness of a node from its status information (from extract_node_status)"""
        for condition in node.get("status", {}).get("conditions", []):
            if condition.get("type") == "Ready":
                return condition
        return None
    
    def extract_cluster_labels(self):
        """Similar to extract_cluster_capacity but with node labels.
        - total --> nodes labels as reported in node labels
        - online --> nodes labels (for those with status Ready) as reported in node labels
        """
        fn = lambda node: node.get("metadata", {}).get("labels", {})
        return self._extract_resources(fn=fn)
    
    def extract_node_conditions(self, status, conditions=None):
        """Helper to parse raw JSON conditions instead of V1NodeCondition objects"""
        extracted = {}
        node_conditions = status.get("conditions", [])
        
        for cond in node_conditions:
            type_name = cond.get("type")
            if conditions is None or type_name in conditions:
                extracted[type_name] = cond.get("status") == "True"
                
        return extracted
    
    def get_nodes_states(self, conditions=None, node_labels=None):
        """Get the status of nodes on certain conditions (default all)"""
        # 1. Fetch only the necessary fields to reduce I/O
        # Note: 'status' is excluded in PartialObjectMetadata, so we use a field selector 
        # or just raw JSON if we need the full status.

        if node_labels is not None:
            selector = ",".join([f"{key}={value}" if value is not None else key for key, value in node_labels.items()])
        else:
            selector = None

        response = self.core_api.list_node(_preload_content=False, label_selector=selector)
        nodes_data = json.loads(response.data)
        
        node_status = {}
        
        for node in nodes_data.get("items", []):
            metadata = node.get("metadata", {})
            name = metadata.get("name")
            spec = node.get("spec", {})
            status = node.get("status", {})
            
            # 2. Direct dictionary access is ~10x faster than pod.spec.unschedulable
            node_status[name] = self.extract_node_conditions(status=status, conditions=conditions)
            # 3. Handle 'unschedulable' (False is the K8s default if the field is missing)
            node_status[name]["unschedulable"] = spec.get("unschedulable", False)
            
        return node_status
    
    def get_nodes(self):
        node_list = self.core_api.list_node(_preload_content=False)
        nodes_data = json.loads(node_list.data)
        nodes = []
        for spec in nodes_data.get("items", []):
            nodes.append(spec.get("metadata", {}).get("name"))
        return nodes

    def get_node_ips(self, type="InternalIP"):
        node_list = self.core_api.list_node(_preload_content=False)
        nodes_data = json.loads(node_list.data)
        nodes = {}
        for spec in nodes_data.get("items", []):
            node_name = spec.get("metadata", {}).get("name")
            # parse address
            address = ""
            for addr in spec.get("status", {}).get("addresses", []):
                if addr.get("type") == type:
                    address = addr.get("address")
            nodes[node_name] = address
        return nodes
    
    def get_nodes_with_labels(self, labels: dict) -> list:
        """
        Get list of nodes that contain one or more specified labels using server-side filtering
        
        Args:
            labels (dict): Dictionary of label key-value pairs to match
            
        Returns:
            list: List of node names that match the specified labels
        """
        # Build label selector string for server-side filtering
        selector = ",".join([f"{key}={value}" if value is not None else key for key, value in labels.items()])
        
        # Use server-side label selector - much more efficient than client-side filtering
        nodes = self.core_api.list_node(label_selector=selector, _preload_content=False)
        nodes_data = json.loads(nodes.data)
        
        # Extract just the node names
        return [node.get("metadata", {}).get("name") for node in nodes_data.get("items", [])]

    def get_services_with_labels(self, labels: dict[str, Union[str,None]], namespace: str) -> list:
        selector = ",".join([f"{key}={value}" if value is not None else key for key, value in labels.items()])
        services = self.core_api.list_namespaced_service(
            namespace=namespace,
            label_selector=selector,
            _preload_content=False
        )
        raw_data = json.loads(services.data)

        return raw_data.get("items", [])

    
    def get_nodes_with_pressure(self, pressures=["DiskPressure", "MemoryPressure", "PIDPressure"]):
        """Get nodes with pressure signals"""
        # 1. Fetch raw JSON to bypass expensive object creation
        response = self.core_api.list_node(_preload_content=False)
        nodes_data = json.loads(response.data)

        all_pressures = {}
    
        for node in nodes_data.get("items", []):
            name = node["metadata"]["name"]
            status = node.get("status", {})
            
            active_pressures = { key: value for key, value in self.extract_node_conditions(status=status, conditions=pressures).items() if value }
            
            if active_pressures:
                all_pressures[name] = active_pressures
                
        return all_pressures
    
    def get_pods_with_status(self, node_name, statuses=["Failed", "Unknown"]): # Failed, Running, Succeeded, Pending, Unknown
        """Get pods with failing statuses (or any other specific status)"""
        pods = self.core_api.list_pod_for_all_namespaces(watch=False)
        pods_on_node = [pod for pod in pods.items if pod.spec.node_name == node_name]
        all_pods = {}
        for pod in pods_on_node:
            if pod.status.phase in statuses:
                all_pods[pod.metadata.name] = pod.status.phase
        return all_pods
    
    def get_unschedulable_pods(self):
        """Get pods that cannot be scheduled due to lack of resources"""
        pods = self.core_api.list_pod_for_all_namespaces(watch=False)
        # Filter for pending pods due to insufficient resources
        pending_pods = []
        for pod in pods.items:
            if pod.status.phase == 'Pending':
                for condition in pod.status.conditions or []:
                    if condition.reason == 'Unschedulable':
                        if 'Insufficient' in condition.message:
                            pending_pods.append(pod)
                            break
        # Print the pending pods
        unschedulable = {}
        for pod in pending_pods:
            unschedulable[pod.metadata.name] = {
                "namespace": pod.metadata.namespace,
                "reason": pod.status.conditions[-1].message
            }
        return unschedulable
    
    def get_total_allocatable_resources(self, node_names=None):
        """Get total allocatable resources (available and used) in the cluster"""
        total_resources = self._extract_resources(
            fn=lambda node: node.get("status", {}).get("allocatable", {}),
            node_names=node_names)
        
        resources = total_resources["total"]
        # aggregate gpu utilisation info (vram only)
        gpu_utilisation = self.get_gpu_utilisation()
        gpu_metrics = defaultdict(float)
        for gid, metrics in gpu_utilisation.items():
            try:
                gpu_metrics["vram"] += metrics["hami_gpu_memory_limit_bytes"]
            except:
                pass
        for metric, value in gpu_metrics.items():
            resources[metric] = value
        return resources
    
    def get_available_resources(self, node_names=None):
        """Gets available resources (not currently used) in the cluster:
        - cpu
        - memory
        - gpus
        - pods
        """
        total_resources = self._extract_resources(fn=lambda node: node.get("status", {}).get("allocatable", {}), node_names=node_names)
        available_resources = total_resources["online"]

        # remove requested (and used) resources
        raw_pods = self.core_api.list_pod_for_all_namespaces(_preload_content=False)
        pods_dict = json.loads(raw_pods.data)
        for pod in pods_dict.get("items", []):
            node_name = pod.get("spec", {}).get("nodeName")
            if node_names is not None and node_name not in node_names:
                continue
            if node_name and pod.get("status", {}).get("phase") == 'Running':
                available_resources["pods"] -= 1
                for container in pod.get("spec", {}).get("containers", []):
                    reqs = container.get("resources", {}).get("requests", {})
                    if reqs:
                        for resource in available_resources.keys():
                            if resource in reqs:
                                available_resources[resource] -= cast_resource_value(reqs[resource])
        
        # aggregate gpu utilisation info (vram only)
        gpu_utilisation = self.get_gpu_utilisation()
        gpu_metrics = defaultdict(float)
        for gid, metrics in gpu_utilisation.items():
            try:
                gpu_metrics["vram"] += metrics["hami_gpu_memory_limit_bytes"] - metrics["hami_gpu_memory_allocated_bytes"]
            except:
                pass
        for metric, value in gpu_metrics.items():
            available_resources[metric] = value
            
        return available_resources

    def get_node_labels(self, node_names=None, label_filter=None):
        # Fetch raw JSON to avoid expensive object instantiation
        kwargs = {"_preload_content": False}
        if label_filter:
            kwargs["label_selector"] = ",".join(
                [f"{key}={value}" if value is not None else key for key, value in label_filter.items()]
            )
        response = self.core_api.list_node(**kwargs)
        nodes_data = json.loads(response.data)
        
        return {
            node["metadata"]["name"]: {
                k: v for k, v in node["metadata"].get("labels", {}).items()
            }
            for node in nodes_data.get("items", []) if node_names is None or node["metadata"]["name"] in node_names
        }
    
    def get_node_annotations(self, node_names=None):
        # Fetch raw JSON to avoid expensive object instantiation
        response = self.core_api.list_node(_preload_content=False)
        nodes_data = json.loads(response.data)
        
        return {
            node["metadata"]["name"]: node["metadata"].get("annotations", {})
            for node in nodes_data.get("items", []) if node_names is None or node["metadata"]["name"] in node_names
        }

    def get_node_available_resources(self, node_names=None):
        """Gets available resources (not currently used) in the cluster disaggregated per node:
        - cpu
        - memory
        - gpus
        - pods

        """
        total_resources = self._extract_resources(fn=lambda node: node.get("status", {}).get("allocatable", {}), node_names=node_names, aggregate=False)
        available_resources = {node: value["online"] for node, value in total_resources.items()}

        # get raw data (more efficient)
        raw_pods = self.core_api.list_pod_for_all_namespaces(field_selector="status.phase=Running", _preload_content=False)
        pods_dict = json.loads(raw_pods.data)

        # parse resources used by running pods
        for pod in pods_dict.get('items', []):
            spec = pod.get('spec', {})
            node_name = spec.get('nodeName')
            if node_name not in available_resources:
                continue
                
            available_resources[node_name]["pods"] -= 1
            for container in spec.get('containers', []):
                reqs = container.get('resources', {}).get('requests', None)
                if reqs:
                    for resource in available_resources[node_name].keys():
                        if resource in reqs:
                            available_resources[node_name][resource] -= cast_resource_value(reqs[resource])
        # add GPU utilisation info (only vram for now)
        gpu_utilisation = self.get_gpu_utilisation()
        for node_name, node_resources in available_resources.items():
            node_resources["gpus"] = []
            for gid, values in gpu_utilisation.items():
                if node_name == values["node"]:
                    node_resources["gpus"].append({
                        "name": values["name"],
                        "gpu_id": gid,
                        "vram": values["hami_gpu_memory_limit_bytes"] - values["hami_gpu_memory_allocated_bytes"]
                    })

        return available_resources

    def get_gpu_metrics(self):
        """Using hami metrics endpoint to get gpu metrics"""

        gpu_metrics = {}
        url = f"http://0.0.0.0:31993/metrics" if not self.in_cluster else "http://hami-vgpu-scheduler.kalavai.svc:31993/metrics"
        try:
            response = requests.get(url)
            metrics = text_string_to_metric_families(response.text)
            for family in metrics:
                gpu_metrics[family.name] = []
                for sample in family.samples:
                    gpu_metrics[family.name].append({
                        "name": sample.name,
                        "value": sample.value,
                        "labels": sample.labels
                    })
            return gpu_metrics
        except Exception as e:
            return {"error": f"Error when extracting GPU metrics: {str(e)}"}
        
    def get_gpu_utilisation(self):
        metrics = self.get_gpu_metrics()

        if "error" in metrics:
            return metrics
        
        # parse GPU info
        gpu_memory_utilisation = {}
        for metric in metrics.get("hami_node_gpu_overview", []):
            gpu_memory_utilisation[metric["labels"].get("device_uuid", "")] = {
                "name": metric["labels"].get("device_type", ""),
                "node": metric["labels"].get("node", ""),
                "workloads": metric["labels"].get("shared_containers", "")
            }

        # parse GPU memory utilisation
        for metric in ["hami_gpu_memory_limit_bytes", "hami_gpu_memory_allocated_bytes", "hami_gpu_core_limit_ratio", "hami_gpu_core_allocated_ratio"]:
            for values in metrics.get(metric, []):
                gpu_memory_utilisation[values["labels"]["device_uuid"]].update(
                    {
                        metric: values["value"]
                    }
                )
        

        return gpu_memory_utilisation
    
    def get_node_gpus(self, node_names=None, gpu_key="hami.io/node-nvidia-register"):

        nodes = [node for node in self.core_api.list_node().items if node_names is None or node.metadata.name in node_names]

        gpu_info = {n.metadata.name: {"gpus": []} for n in nodes}
        # pre-fetch all info at once
        import time
        t = time.time()
        annotations = self.get_node_annotations()
        logger.debug("---> get_node_annotations %s", time.time()-t)
        labels = self.get_node_labels(label_prefix="")
        logger.debug("---> get_node_labels %s", time.time()-t)
        node_states = self.get_nodes_states()
        logger.debug("---> get_nodes_states %s", time.time()-t)
        node_resources = self.get_node_available_resources()
        logger.debug("---> get_node_available_resources %s", time.time()-t)
        for node in nodes:
            # parse different GPU backends (AMD, NVIDIA)
            name = node.metadata.name
            for backend in ["nvidia.com/gpu", "amd.com/gpu"]:
                gpu_capacity = node.status.capacity.get(backend, "0")
                if gpu_capacity == "0":
                    continue
                gpu_info[name]["available"] = node_resources[name][backend]
                gpu_info[name]["capacity"] = gpu_capacity

                if backend == "nvidia.com/gpu":
                    # extract model information
                    # for n, node_annotations in annotations.items():
                    #     if n != node.metadata.name:
                    #         continue
                    node_annotations = annotations[name]

                    if gpu_key not in node_annotations:
                        continue
                    gpus = node_annotations[gpu_key].split(":")
                    for gpu_data in gpus:
                        data = gpu_data.split(",")
                        if len(data) < 6:
                            continue
                        try:
                            mem = f"{math.floor(int(data[2])/1000)}G"
                        except:
                            mem = data[2]
                        gpu_info[name]["gpus"].append({
                            "ready": node_states[name]["Ready"],
                            "memory": mem,
                            "model": data[4]
                        })
                if backend == "amd.com/gpu":
                    
                    # for n, node_annotations in labels.items():
                    #     if n != node.metadata.name:
                    #         continue
                    node_annotations = labels[name]
                        
                    memory = None
                    model = None
                    if "amd.com/gpu.vram" in node_annotations:
                        memory = node_annotations["amd.com/gpu.vram"]
                    if "amd.com/gpu.family" in node_annotations:
                        model = node_annotations["amd.com/gpu.family"]
                    if memory is not None and model is not None:
                        gpu_info[name]["gpus"].append({
                            "ready": node_states[name]["Ready"],
                            "memory": memory,
                            "model": f"AMD GPU {model}"
                        })
        return gpu_info
    
    def read_node(self, node_names: list=None):
        nodes = self.get_nodes()
        nodes_info = {}
        for node in nodes:
            if node_names is not None and node not in node_names:
                continue
            nodes_info[node] = self.core_api.read_node(node)
        
        return force_serialisation(nodes_info)

    def get_node_resources(self, node_names: list=None):
        nodes_info = self.read_node(node_names=node_names)
        nodes_resources = {}
        # add GPU information and append it to nodes info (vram only)
        gpu_utilisation = self.get_gpu_utilisation()
        for node_name, node_spec in nodes_info.items():
            nodes_resources[node_name] = {
                key: cast_resource_value(value) for key, value in node_spec["status"]["allocatable"].items()
            }
            nodes_resources[node_name]["gpus"] = []
            for gid, values in gpu_utilisation.items():
                if node_name == values["node"]:
                    nodes_resources[node_name]["gpus"].append({
                        "gpu_id": gid,
                        "vram": values["hami_gpu_memory_limit_bytes"]
                    })
        return force_serialisation(nodes_resources)
    
    def delete_node(self, node_name):
        return self.core_api.delete_node(node_name)
    
    def set_node_schedulable(self, node_name, state):
        # first drain the node
        if not state:
            pods = self.core_api.list_pod_for_all_namespaces(watch=False)
            for pod in pods.items:
                if pod.spec.node_name != node_name:
                    continue
                print(f"******* Evicting pod {pod.metadata.name} ({pod.metadata.namespace})")
                body = client.V1Eviction(
                    metadata=client.V1ObjectMeta(
                        name=pod.metadata.name,
                        namespace=pod.metadata.namespace
                    ),
                    delete_options=client.V1DeleteOptions()
                )
                self.core_api.create_namespaced_pod_eviction(
                    pod.metadata.name,
                    pod.metadata.namespace,
                    body
                )

        # then set unschedulable
        body = {
            "spec": {
                "unschedulable": not state
            }
        }
        return self.core_api.patch_node(node_name, body)

    def add_annotation_to_node(self, node_labels: dict, annotation: dict):
        """
        Add annotations to nodes that match the specified labels.
        
        Args:
            node_labels (dict): Dictionary of label key-value pairs to match
            annotation (dict): Dictionary of annotations to add to matching nodes
            
        Returns:
            list: List of node names that were updated
        """
        nodes = self.core_api.list_node()
        updated_nodes = []
        
        for node in nodes.items:
            # Check if all specified labels match
            if all(node.metadata.labels.get(key) == value for key, value in node_labels.items()):
                # Create a patch body with the new annotations
                patch_body = {
                    "metadata": {
                        "annotations": annotation
                    }
                }
                try:
                    # Patch the node with the new annotations
                    self.core_api.patch_node(node.metadata.name, patch_body)
                    updated_nodes.append(node.metadata.name)
                except Exception as e:
                    print(f"Failed to update node {node.metadata.name}: {str(e)}")
                    
        return updated_nodes

    def add_labels_to_node(self, node_name: str, new_labels: dict):
        """
        Add labels to a specific node by its name.
        
        Args:
            node_name (str): Name of the node to update
            new_labels (dict): Dictionary of labels to add to the node
            
        Returns:
            bool: True if the node was successfully updated, False otherwise
        """
        try:
            # Create a patch body with the new labels
            patch_body = {
                "metadata": {
                    "labels": new_labels
                }
            }
            # Patch the node with the new labels
            self.core_api.patch_node(node_name, patch_body)
            return True
        except Exception as e:
            print(f"Failed to update node {node_name}: {str(e)}")
            return False

    def kube_deploy(self, yaml_strs):
        yamls = yaml_strs.split("---")
        result = True
        for yaml_str in yamls:
            print("DEPLOYING YAML")
            yaml_obj =  yaml.safe_load(yaml_str)
            print(yaml_obj)
            # load kubernetes client
            k8s_client = client.api_client.ApiClient()
            # create pods from yaml object
            try:
                res = utils.create_from_yaml(
                    k8s_client,
                    yaml_objects=[yaml_obj],
                )
                print(res)
            except Exception as e:
                result = False
                print(str(e))
        return result
    

    def kube_deploy_plus(self, yaml_strs, force_namespace=None):
        # create namespace if not exists, ignore if it does
        try:
            if force_namespace is not None:
                self.create_namespace(name=force_namespace)
        except:
            pass
        yamls = yaml_strs.split("---")
        deployment_results = defaultdict(list)
        dyn_client = dynamic.DynamicClient(client.api_client.ApiClient())
        for yaml_str in yamls:
            if yaml_str.strip():  # Check if the yaml_str is not just whitespace
                yaml_obj = yaml.safe_load(yaml_str)
                try:
                    # Attempt custom deployment
                    api_version = yaml_obj["apiVersion"][yaml_obj["apiVersion"].index("/")+1:] if "/" in yaml_obj["apiVersion"] else yaml_obj["apiVersion"]
                    # Using Dynamic API
                    api = dyn_client.resources.get(
                        api_version=api_version,
                        kind=yaml_obj["kind"],
                    )
                    if force_namespace is not None:
                        namespace = force_namespace
                    else:
                        if "metadata" in yaml_obj and "namespace" in yaml_obj["metadata"]:
                            namespace = yaml_obj["metadata"]["namespace"]
                        else:
                            namespace = "default"
                    print(f"----> Deploying {yaml_obj['kind']} to {api_version} in Namespace: {namespace}")
                    res = api.create(body=yaml_obj, namespace=namespace)
                    deployment_results["successful"].append(str(res))
                except Exception as e:
                    print(f"Failed automated deployment. ********{str(e)}********")
                    deployment_results["failed"].append({"yaml": yaml_str, "error": str(e)})
                    # try:
                    #     namespace = force_namespace if force_namespace is not None else "default"
                    #     res = utils.create_from_yaml(
                    #         k8s_client,
                    #         yaml_objects=[yaml_obj],
                    #         namespace=namespace
                    #     )
                    #     # Assuming res contains some identifiable information about the resource
                    #     deployment_results["successful"].append(str(res))
                    # except Exception as e:
                    #     # Append the yaml that failed and the exception message for clarity
                    #     deployment_results["failed"].append({"yaml": yaml_str, "error": str(e)})

        return deployment_results
    
    def kube_deploy_custom_object(self, group, api_version, namespace, plural, body):
        deployment_results = {
            "successful": [],
            "failed": []
        }
        api = client.CustomObjectsApi(client.api_client.ApiClient())
        if isinstance(body, str):
            body = yaml.safe_load(body)
        try:
            res = api.create_namespaced_custom_object(
                group,
                api_version,
                namespace,
                plural,
                body
            )
            # Assuming res contains some identifiable information about the resource
            deployment_results["successful"].append(str(res))
        except Exception as e:
            # Append the yaml that failed and the exception message for clarity
            deployment_results["failed"].append({"yaml": body, "error": str(e)})

        return deployment_results

    def kube_patch_custom_object(self, name, group, api_version, namespace, plural, patched_body):
        deployment_results = {
            "successful": [],
            "failed": []
        }
        api = client.CustomObjectsApi(client.api_client.ApiClient())
        if isinstance(patched_body, str):
            patched_body = yaml.safe_load(patched_body)
        try:
            res = api.patch_namespaced_custom_object(
                group,
                api_version,
                namespace,
                plural,
                name,
                patched_body
                #content_type="application/merge-patch+json"
            )
            # Assuming res contains some identifiable information about the resource
            deployment_results["successful"].append(str(res))
        except Exception as e:
            # Append the yaml that failed and the exception message for clarity
            deployment_results["failed"].append({"yaml": patched_body, "error": str(e)})

        return deployment_results

    def create_or_update_secret(self, name: str, namespace: str, data: dict, encrypt_data: bool = True):
        # Handle data encoding based on encrypt_data flag
        if encrypt_data:
            # Ensure data is base64 encoded for opaque secrets
            encoded_data = {}
            for key, value in data.items():
                if isinstance(value, str):
                    # If already base64 encoded, don't double encode
                    try:
                        base64.b64decode(value, validate=True)
                        encoded_data[key] = value
                    except Exception:
                        # Not base64 encoded, encode it
                        encoded_data[key] = base64.b64encode(value.encode()).decode()
                else:
                    # Convert to string and encode
                    encoded_data[key] = base64.b64encode(str(value).encode()).decode()
        else:
            # Store data as-is without encoding
            encoded_data = data
        
        try:
            # Try to create the secret first
            secret = self.core_api.create_namespaced_secret(
                namespace=namespace,
                body={
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": name,
                        "namespace": namespace
                    },
                    "type": "Opaque",
                    "data": encoded_data
                }
            )
        except client.exceptions.ApiException as e:
            if e.status == 409:  # Conflict - secret already exists
                # Update the existing secret
                secret = self.core_api.patch_namespaced_secret(
                    name=name,
                    namespace=namespace,
                    body={
                        "data": encoded_data
                    }
                )
            else:
                raise
        return secret
    
    def create_or_update_configmap(self, name: str, namespace: str, data: dict):
        try:
            # Try to create the ConfigMap first
            configmap = self.core_api.create_namespaced_config_map(
                namespace=namespace,
                body={
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": name,
                        "namespace": namespace
                    },
                    "data": data
                }
            )
        except client.exceptions.ApiException as e:
            if e.status == 409:  # Conflict - ConfigMap already exists
                # Update the existing ConfigMap
                configmap = self.core_api.patch_namespaced_config_map(
                    name=name,
                    namespace=namespace,
                    body={
                        "data": data
                    }
                )
            else:
                raise
        return configmap
    
    def create_or_update_user_data(self, name: str, namespace: str, data: dict, encrypted: bool = True):
        if encrypted:
            # Create or update Secret
            return self.create_or_update_secret(name, namespace, data, encrypt_data=True)
        else:
            # Create or update ConfigMap
            return self.create_or_update_configmap(name, namespace, data)
    
    def get_user_data(self, name: str, namespace: str, encrypted: bool = True):
        try:
            if encrypted:
                # Get Secret
                secret = self.core_api.read_namespaced_secret(name=name, namespace=namespace)
                return {
                    "name": secret.metadata.name,
                    "namespace": secret.metadata.namespace,
                    "type": "Secret",
                    "data": secret.data,
                    "created_at": secret.metadata.creation_timestamp.isoformat() if secret.metadata.creation_timestamp else None
                }
            else:
                # Get ConfigMap
                configmap = self.core_api.read_namespaced_config_map(name=name, namespace=namespace)
                return {
                    "name": configmap.metadata.name,
                    "namespace": configmap.metadata.namespace,
                    "type": "ConfigMap", 
                    "data": configmap.data,
                    "created_at": configmap.metadata.creation_timestamp.isoformat() if configmap.metadata.creation_timestamp else None
                }
        except client.exceptions.ApiException as e:
            if e.status == 404:
                resource_type = "Secret" if encrypted else "ConfigMap"
                return {"error": f"{resource_type} '{name}' not found in namespace '{namespace}'"}
            else:
                raise
        except Exception as e:
            print(f"Error getting user data: {str(e)}")
            raise Exception(f"Failed to get user data: {str(e)}")
    
    def deploy_template(
        self,
        name,
        priority,
        replicas,
        target_labels,
        target_labels_ops,
        namespace,
        template_chart,
        template_values,
        template_repo,
        template_version=None,
        is_update=False,
        random_suffix=True,
        resources=None
    ):
        """
        Deploy KalavaiJob (templated jobs)
        
        Use the is_update flag to apply an update to an existing job
        """
        name = sanitize_kubernetes_name(name + "-" + str(uuid.uuid4())[:6]) if not is_update and random_suffix else name

        # get template category
        template_category = self.helm_show_chart(chart_name=f"{template_repo}/{template_chart}").get("annotations", {}).get("category", "unknown")
        body = {
            "apiVersion": "kalavai.net/v1",
            "kind": "KalavaiJob",
            "metadata": {
                "name": name,
                "labels": {
                    TEMPLATE_CATEGORY_LABEL: template_category,
                    TEMPLATE_TYPE_LABEL: template_chart
                }
            },
            "spec": {
                "template": {
                    "chart": template_chart,
                    "repo": template_repo,
                    "version": template_version,
                    "values": template_values
                },
                "priorityClassName": priority,
                "replicas": replicas,
                "nodeSelectors": target_labels,
                "nodeSelectorsOps": target_labels_ops,
                "resources": resources
            }
        }
        result = self.kube_deploy_custom_object(
            group="kalavai.net",
            api_version="v1",
            namespace=namespace,
            plural="kalavaijobs",
            body=body
        )

        return force_serialisation(result)

    def patch_template(
        self,
        name,
        namespace,
        spec
    ):
        """
        Patch KalavaiJob (templated jobs)
        
        Use the is_update flag to apply an update to an existing job
        """
        
        patched_body = {
            "apiVersion": "kalavai.net/v1",
            "kind": "KalavaiJob",
            "spec": spec
        }
        result = self.kube_patch_custom_object(
            name=name,
            group="kalavai.net",
            api_version="v1",
            namespace=namespace,
            plural="kalavaijobs",
            patched_body=patched_body
        )

        return force_serialisation(result)
    
    def set_template_suspend(
        self,
        name,
        namespace,
        suspend: bool
    ):
        """Set spec.suspend on a KalavaiJob object."""

        patched_body = {
            "apiVersion": "kalavai.net/v1",
            "kind": "KalavaiJob",
            "spec": {"suspend": suspend}
        }
        result = self.kube_patch_custom_object(
            name=name,
            group="kalavai.net",
            api_version="v1",
            namespace=namespace,
            plural="kalavaijobs",
            patched_body=patched_body
        )

        return force_serialisation(result)

    def kube_get_custom_objects(self, group, api_version, namespace, plural, label_selector=None):

        try:
            objects =  client.CustomObjectsApi().list_namespaced_custom_object(
                group,
                api_version,
                namespace,
                plural,
                label_selector=label_selector)
            
            return objects
        except Exception as e:
            print(f"[WARNING]: Error when getting custom objects: {str(e)}")
            return []
    
    def kube_get_status_custom_object(self, name, group, api_version, namespace, plural):
        try:
            api = client.CustomObjectsApi(client.api_client.ApiClient())
            res = api.get_namespaced_custom_object_status(
                group,
                api_version,
                namespace,
                plural,
                name
            )
            return res["status"]["conditions"]
        except:
            return None

    def kube_delete_custom_object(self, name, group, api_version, plural, namespace):
        api = client.CustomObjectsApi(client.api_client.ApiClient())
        res = api.delete_namespaced_custom_object(
            group,
            api_version,
            namespace,
            plural,
            name
        )
        return res
    
    def get_logs_for_pod(self, pod, namespace, tail_lines=100):
        response = self.core_api.read_namespaced_pod_log(
            name=pod,
            namespace=namespace,
            tail_lines=tail_lines
        )
        return response

    def describe_pod(self, pod, namespace):
        response = self.core_api.read_namespaced_pod(
            name=pod,
            namespace=namespace
        )
        return force_serialisation(response)
    
    def find_pods_with_label(self, labels: dict, namespace: str=None):

        resources_found = defaultdict(dict)
        resource_types = {
            'pod': self.core_api.list_pod_for_all_namespaces if namespace is None else self.core_api.list_namespaced_pod
        }
        label_selector = ",".join(
            [f"{label_key}={label_value}" if label_value is not None else label_key for label_key, label_value in labels.items()]
        )
        label_key = "-".join(labels.keys())
        for resource_type, list_func in resource_types.items():
            try:
                resources = list_func(label_selector=label_selector) if namespace is None else list_func(namespace, label_selector=label_selector)
                if resources.items:
                    for resource in resources.items:
                        # place pod under the label value it matched against
                        resources_found[resource.metadata.labels[label_key]][resource.metadata.name] = resource.to_dict()
                        #resources_found[resource.metadata.name] = resource.to_dict()
            except Exception as e:
                print(f"Exception when checking for {resource_type}: {e}")

        return force_serialisation(resources_found)
    
    def get_specs_for_pod(self, pod_name, namespace):
        return self.core_api.read_namespaced_pod(
            name=pod_name,
            namespace=namespace
        )
    
    def list_pod_names_for_labels(self, labels, namespace=None):
        """Return list of (label_match, pod_name) for pods matching labels."""
        match = self.find_pods_with_label(
            namespace=namespace,
            labels=labels
        )
        result = []
        for label_match, pods in match.items():
            for pod_name in pods.keys():
                result.append((label_match, pod_name))
        return result

    def open_log_stream(self, pod, namespace, tail_lines=100, follow=True,
                        previous=False, timestamps=False, since_seconds=None):
        """Open a streaming log response for a pod. Caller must close/release it."""
        kwargs = dict(
            name=pod,
            namespace=namespace,
            tail_lines=tail_lines,
            follow=follow,
            previous=previous,
            timestamps=timestamps,
            _preload_content=False,
        )
        if since_seconds is not None:
            kwargs["since_seconds"] = since_seconds
        return self.core_api.read_namespaced_pod_log(**kwargs)

    def get_logs_for_labels(self, labels, namespace=None, tail_lines=100):
        """Get logs for all pods that match a label key:value"""
        match = self.find_pods_with_label(
            namespace=namespace,
            labels=labels
        )
        logs = defaultdict(dict)
        for label_match, pods in match.items():
            for pod_name in pods.keys():
                logs[label_match][pod_name] = self.get_logs_for_pod(pod=pod_name, namespace=namespace, tail_lines=tail_lines)
                # {
                #     "logs": self.get_logs_for_pod(pod=pod_name, namespace=namespace, tail_lines=tail_lines),
                #     "pod": force_serialisation(self.get_specs_for_pod(pod_name=pod_name, namespace=namespace))
                # }
        
        return logs
    
    def describe_pods_for_labels(self, labels, namespace):
        """Get describe for all pods that match a label key:value"""
        match = self.find_pods_with_label(
            namespace=namespace,
            labels=labels
        )
        logs = defaultdict(dict)
        for label_match, pods in match.items():
            for pod_name, pod in pods.items():
                logs[label_match][pod_name] = self.describe_pod(pod=pod_name, namespace=namespace)
        return logs
    
    def list_namespaces(self):
        namespaces = self.core_api.list_namespace()
        return [ns["metadata"]["name"] for ns in force_serialisation(namespaces.items)]
    
    def list_namespaced_lws(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="leaderworkerset.x-k8s.io",
            api_version="v1",
            plural="leaderworkersets",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_lws(self, name, namespace):
        return self.kube_delete_custom_object(
            group="leaderworkerset.x-k8s.io",
            api_version="v1",
            plural="leaderworkersets",
            name=name,
            namespace=namespace
        )
    
    def list_namespaced_vcjob(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="batch.volcano.sh",
            api_version="v1alpha1",
            plural="jobs",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_vcjob(self, name, namespace):
        return self.kube_delete_custom_object(
            group="batch.volcano.sh",
            api_version="v1alpha1",
            plural="jobs",
            name=name,
            namespace=namespace
        )
    
    def list_namespaced_raycluster(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="ray.io",
            api_version="v1",
            plural="rayclusters",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_raycluster(self, name, namespace):
        return self.kube_delete_custom_object(
            group="ray.io",
            api_version="v1",
            plural="rayclusters",
            name=name,
            namespace=namespace
        )
    
    def list_namespaced_rayservice(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="ray.io",
            api_version="v1",
            plural="rayservices",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_rayservice(self, name, namespace):
        return self.kube_delete_custom_object(
            group="ray.io",
            api_version="v1",
            plural="rayservices",
            name=name,
            namespace=namespace
        )
    
    def list_namespaced_kalavaijob(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="kalavai.net",
            api_version="v1",
            plural="kalavaijobs",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_kalavaijob(self, name, namespace):
        return self.kube_delete_custom_object(
            group="kalavai.net",
            api_version="v1",
            plural="kalavaijobs",
            name=name,
            namespace=namespace
        )

    def list_namespaced_helmrelease(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="helm.toolkit.fluxcd.io",
            api_version="v2",
            plural="helmreleases",
            namespace=namespace,
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_helmrelease(self, name, namespace):
        return self.kube_delete_custom_object(
            group="helm.toolkit.fluxcd.io",
            api_version="v2",
            plural="helmreleases",
            name=name,
            namespace=namespace
        )
    
    def list_namespaced_middleware(self, namespace, label_selector):
        resources = self.kube_get_custom_objects(
            group="traefik.io",
            api_version="v1alpha1",
            namespace=namespace,
            plural="middlewares",
            label_selector=label_selector
        )
        return resources

    def delete_namespaced_middleware(self, name, namespace):
        return self.kube_delete_custom_object(
            group="traefik.io",
            api_version="v1alpha1",
            plural="middlewares",
            name=name,
            namespace=namespace
        )
    
    def get_pods_status_for_label(self, labels, namespace=None):
        res = self.find_pods_with_label(
            labels=labels,
            namespace=namespace
        )
        pod_statuses = defaultdict(dict)
        for match_label_value, pods in res.items():

            for pod in pods.values():
                if pod["status"]["phase"] == "Running":
                    status = "Ready" if all([s["ready"] for s in pod["status"]["container_statuses"]]) else "Working"
                else:
                    status = pod["status"]["phase"]
                pod_statuses[match_label_value][pod["metadata"]["name"]] = {
                    "status": status,
                    "conditions": force_serialisation(pod["status"]["container_statuses"]),
                    "node_name": pod["spec"]["node_name"],
                    "namespace": pod["metadata"]["namespace"]
                }

        return pod_statuses
    
    def get_ports_for_services(self, label_key:str, label_value=None, types=["NodePort"], namespace=None):
        # pull only the service with the given label
        label_selector = label_key if label_value is None else f"{label_key}={label_value}"
        if namespace is None:
            resources = self.core_api.list_service_for_all_namespaces(watch=False, label_selector=label_selector)
        else:
            resources = self.core_api.list_namespaced_service(watch=False, namespace=namespace, label_selector=label_selector)
        service_ports = defaultdict(dict)
        def to_dict(service_port):
            return {
                "node_port": service_port.node_port,
                "port": service_port.port,
                "protocol": service_port.protocol,
                "target_port": service_port.target_port,
                "name": service_port.name
            }
        if resources.items:
            for service in resources.items:
                if types is not None and service.spec.type not in types:
                    continue
                service_ports[service.metadata.labels[label_key]][service.metadata.name] = {
                    "type": service.spec.type,
                    "ports": [to_dict(p) for p in service.spec.ports]
                }
                # service_ports[service.metadata.name] = {
                #     "type": service.spec.type,
                #     "ports": [to_dict(p) for p in service.spec.ports]
                # }

        return service_ports
    
    def deploy_storage_claim(
            self,
            name: str,
            namespace: str,
            labels: dict,
            access_modes: list,
            storage_class_name: str,
            storage_size: int,
            **kwargs
    ):
        body = client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(
                name=name,
                labels=labels
            ),
            spec=client.V1PersistentVolumeClaimSpec(
                access_modes=access_modes,
                storage_class_name=storage_class_name,
                resources=client.V1ResourceRequirements(
                    requests={"storage": f"{storage_size}Gi"}
                )
            )
        )
        result = self.core_api.create_namespaced_persistent_volume_claim(
            namespace,
            body
        )
        return force_serialisation(result)
    
    def deploy_service(
        self,
        name: str,
        namespace: str,
        labels: dict,
        selector_labels: dict,
        service_type: str,
        ports: list[dict],
        **kwargs
    ):
        body = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=name,
                labels=labels
            ),
            spec=client.V1ServiceSpec(
                ports=[client.V1ServicePort(**port) for port in ports],
                selector=selector_labels,
                type=service_type
            )
        )
        result = self.core_api.create_namespaced_service(
            namespace,
            body
        )
        return force_serialisation(result)
    
    def create_namespace(self, name, labels: dict=None):
        """
        Create a namespace with namespace requirements such as:
        - namespace labels
        - Gateway
        - ClusterRoleBinding and Service account
        
        Args:
            name: Namespace name
            labels: Optional labels to apply to the namespace
            
        Returns:
            Dictionary with creation result
        """
        results = {}
        # Prepare labels
        if labels is None:
            labels = {}
        labels.update({
            "istio.io/use-waypoint": f"{name}-waypoint",
            "istio.io/dataplane-mode": "ambient",
            "istio.io/ingress-use-waypoint": "true"
        })
        
        # Create namespace if not exists, otherwise patch with labels
        if name in self.list_namespaces():
            results["namespace"] = force_serialisation(
                self.core_api.patch_namespace(
                    name=name,
                    body={
                        "metadata": {
                            "labels": labels
                        }
                    }
                )
            )
        else:
            results["namespace"] = force_serialisation(
                self.core_api.create_namespace(
                    body=client.V1Namespace(
                        metadata=client.V1ObjectMeta(name=name, labels=labels))
                )
            )
    
        # create account objects
        results["rbac"] = self.create_rbac_for_namespace(namespace=name)
        return results
    
    def delete_namespace(self, name):
        result = self.core_api.delete_namespace(
            name=name
        )
        return force_serialisation(result)
    
    def create_rbac_for_namespace(self, namespace: str):
        """
        Create necessary service account objects for a namespace's functioning:
        - ClusterRoleBinding and ClusterRole
        - Service account
        - Gateway
        """ 
        rbac_api = client.RbacAuthorizationV1Api()
        # Create cluster role
        try:
            cluster_role = rbac_api.create_cluster_role(
                body=client.V1ClusterRole(
                    metadata=client.V1ObjectMeta(name=f"{namespace}-reader-role"),
                    rules=[
                        client.V1PolicyRule(
                            api_groups=[""],
                            resources=["nodes"],
                            verbs=["get", "list", "watch"]
                        )
                    ]
                )
            )
        except Exception as e:
            cluster_role = {"Error": str(e)}
        
        # Create cluster role binding
        try: 
            cluster_role_binding = rbac_api.create_cluster_role_binding(
                body=client.V1ClusterRoleBinding(
                    metadata=client.V1ObjectMeta(name=f"{namespace}-reader-binding"),
                    subjects=[
                        client.V1Subject(
                            kind="ServiceAccount",
                            name="reader-sa",
                            namespace=namespace
                        )
                    ],
                    role_ref=client.V1RoleRef(
                        kind="ClusterRole",
                        name=f"{namespace}-reader-role",
                        api_group="rbac.authorization.k8s.io"
                    )
                )
            )
        except Exception as e:
            cluster_role_binding = {"Error": str(e)}
        
        try:
            # Create service account
            service_account = self.core_api.create_namespaced_service_account(
                namespace=namespace,
                body=client.V1ServiceAccount(
                    metadata=client.V1ObjectMeta(
                        name="reader-sa",
                        namespace=namespace
                    )
                )
            )
        except Exception as e:
            service_account = {"Error": str(e)}
        
        try:
            # Create gateway
            gateway = self.kube_deploy_custom_object(
                group="gateway.networking.k8s.io",
                api_version="v1",
                namespace=namespace,
                plural="gateways",
                body={
                    "apiVersion": "gateway.networking.k8s.io/v1",
                    "kind": "Gateway",
                    "metadata": {
                        "labels": {
                            "istio.io/waypoint-for": "all" # service, workload, all, none
                        },
                        "name": f"{namespace}-waypoint",
                        "namespace": namespace
                    },
                    "spec": {
                        "gatewayClassName": "istio-waypoint",
                        "listeners": [
                            {
                            "name": "mesh",
                            "port": 15008,
                            "protocol": "HBONE"
                            }
                        ]
                    }
                }
            )
        except Exception as e:
            gateway = {"Error": str(e)}
        
        return {
            "cluster_role": force_serialisation(cluster_role),
            "cluster_role_binding": force_serialisation(cluster_role_binding),
            "service_account": force_serialisation(service_account),
            "gateway": force_serialisation(gateway)
        }

    def list_deployments(self, namespace, inspect_services=False):
        """ List deployments in a namespace"""
        k8s_apps = client.AppsV1Api()
        deployments = k8s_apps.list_namespaced_deployment(namespace)
        model_deployments = defaultdict(dict)
        for deployment in deployments.items:
            model_deployments[deployment.metadata.name] = {
                "replicas": deployment.spec.replicas,
                "available_replicas": deployment.status.available_replicas,
                "unavailable_replicas": deployment.status.unavailable_replicas,
                "ready_replicas": deployment.status.ready_replicas,
                "paused": deployment.spec.paused
            }
        
        if inspect_services:
            services = self.core_api.list_namespaced_service(namespace)
            for service in services.items:
                model_deployments[service.metadata.name]["cluster_ip"] = service.spec.cluster_ip
                model_deployments[service.metadata.name]["ports"] = [(port.node_port, port.target_port) for port in service.spec.ports]

        return model_deployments

    def delete_labeled_resources(self, namespace, label_key: str, label_value: str = None):
        """Delete all resources in a namespace with a given label"""

        core_api = client.CoreV1Api()
        apps_api = client.AppsV1Api()
        networking_api = client.NetworkingV1Api()

        deleted_resources = []
        failed_resources = []

        label_selector = label_key if label_value is None else f"{label_key}={label_value}"

        resource_types = {
            'pod': (core_api.list_namespaced_pod, core_api.delete_namespaced_pod),
            'service': (core_api.list_namespaced_service, core_api.delete_namespaced_service),
            'daemonset': (apps_api.list_namespaced_daemon_set, apps_api.delete_namespaced_daemon_set),
            'deployment': (apps_api.list_namespaced_deployment, apps_api.delete_namespaced_deployment),
            'replicaset': (apps_api.list_namespaced_replica_set, apps_api.delete_namespaced_replica_set),
            'statefulset': (apps_api.list_namespaced_stateful_set, apps_api.delete_namespaced_stateful_set),
            'persistentvolumeclaim': (core_api.list_namespaced_persistent_volume_claim, core_api.delete_namespaced_persistent_volume_claim),
            'leaderworkerset': (self.list_namespaced_lws, self.delete_namespaced_lws),
            'raycluster': (self.list_namespaced_raycluster, self.delete_namespaced_raycluster),
            'rayservice': (self.list_namespaced_rayservice, self.delete_namespaced_rayservice),
            'helmrelease': (self.list_namespaced_helmrelease, self.delete_namespaced_helmrelease),
            'job': (self.list_namespaced_vcjob, self.delete_namespaced_vcjob),
            'secret': (core_api.list_namespaced_secret, core_api.delete_namespaced_secret),
            "ingress": (networking_api.list_namespaced_ingress, networking_api.delete_namespaced_ingress),
            "kalavaijob": (self.list_namespaced_kalavaijob, self.delete_namespaced_kalavaijob),
            "middleware": (self.list_namespaced_middleware, self.delete_namespaced_middleware)
        }

        for resource_type, (list_func, delete_func) in resource_types.items():
            try:
                resources = list_func(namespace, label_selector=label_selector)
                is_dict = isinstance(resources, dict)
                items = resources["items"] if is_dict else resources.items
                for resource in items:
                    name = resource["metadata"]["name"] if is_dict else resource.metadata.name
                    try:
                        delete_func(name=name, namespace=namespace)
                        deleted_resources.append(f"{resource_type}/{name}")
                    except Exception as e:
                        failed_resources.append(f"{resource_type}/{name}: {str(e)}")
            except Exception as e:
                print(f"Exception when listing {resource_type}: {e}")

        return {
            "deleted_resources": deleted_resources,
            "failures": failed_resources
        }

    def create_userspace(self,
        name: str, 
        extra_labels: dict=None, 
        resource_quota: dict=None
    ):
        """
        Create a userspace for a given namespace:

        - Namespace with labels, ClusterRoleBinding, Service account and Gateway
        - Resource quota
        """
        results = {}
        # Create namespace
        ns = self.create_namespace(
            name=name,
            labels=extra_labels)
        results.update({"namespace": force_serialisation(ns)})

        # apply optional resource quotas
        if resource_quota is not None:
            rq = self.set_resource_quota(
                namespace=name,
                quotas=resource_quota)
            results.update({"resourcequota": force_serialisation(rq)})
        return results

    def set_resource_quota(self, namespace: str, quotas: str, labels: dict=None):
        """
        Set resource quota for a given namespace
        
        If exists, it will update it
        """

        name = "resource-quota"
        metadata = {"name": name}
        if labels is not None:
            metadata["labels"] = labels
        try:
            self.core_api.delete_namespaced_resource_quota(
                name=name,
                namespace=namespace,
                grace_period_seconds=0
            )
            time.sleep(2)
        except Exception as e:
            print(f"[WARNING]: Error deleting quota for {namespace}: {str(e)}")
        
        result = self.core_api.create_namespaced_resource_quota(
            namespace=namespace,
            body=client.V1ResourceQuota(
                api_version="v1",
                kind="ResourceQuota",
                metadata=metadata,
                spec=client.V1ResourceQuotaSpec(
                    hard=quotas
                )
            )
        )
        return force_serialisation(result)

    def get_resource_quotas(self, namespace: str):
        """
        Get the resource quota for a given namespace, or [] if none exists
        """
        try:
            resource_quotas = self.core_api.list_namespaced_resource_quota(namespace=namespace)
            return force_serialisation(resource_quotas.items)
        except:
            return []
        
    ## HELM RELATED ##
    def helm_add_repo(self, name, url):
        try:
            return HelmClient().repo_add(name=name, url=url)
        except Exception as e:
            return {"error": str(e)}
    
    def helm_update(self):
        try:
            return HelmClient().repo_update()
        except Exception as e:
            return {"error": str(e)}
    
    def helm_show_values(self, chart_name):
        values = HelmClient().show_values(chart_name=chart_name)
        try:
            return yaml.safe_load(values)
        except Exception as e:
            return {"error": str(e)}
    
    def helm_pull_schema(self, chart_name):
        path = "."
        success = HelmClient().pull_chart(chart_name=chart_name, destination=path)
        if not success:
            return {"error": f"Error when pulling chart {chart_name}"}
        # 2. Find the downloaded file
        chart_file = chart_name.split('/')[-1]
        tgz_files = glob.glob(f"{path}/{chart_file}-*.tgz")
        
        if not tgz_files:
            return {"error": f"Chart file for {chart_name} not found. Does it exist?"}

        latest_tgz = tgz_files[0]

        # 3. Extract only the values.schema.json
        schema_data = None
        try:
            with tarfile.open(latest_tgz, "r:gz") as tar:
                for member in tar.getmembers():
                    if member.name.endswith("values.schema.json"):
                        f = tar.extractfile(member)
                        schema_data = json.load(f)
                        break
        finally:
            # Clean up the downloaded tgz file
            if os.path.exists(latest_tgz):
                os.remove(latest_tgz)

        return schema_data if schema_data else {"error": f"No values.schema.json found in {chart_name} chart"}

    def helm_show_chart(self, chart_name):
        try:
            str_data = HelmClient().show_chart(chart_name=chart_name)

            return yaml.safe_load(str_data)
        except Exception as e:
            return {"error": f"Error when fetching metadata for {chart_name}. Does it exist?"}
        
    def helm_repo_search(self, term):
        try:
            return HelmClient().repo_search(keyword=term)
        except Exception as e:
            return {"error": str(e)}
    
    ################
    ## DEPRECATED ##
    ################
    def deploy_flow(
        self,
        deployment_name,
        namespace,
        flow_id,
        flow_url,
        api_key,
        num_cores=1,
        ram_memory="1Gi"
    ):
        # Deploy a deepsparse model
        yaml = create_flow_deployment_yaml(
            values={
                "deployment_name": deployment_name,
                "username": namespace,
                "num_cores": num_cores,
                "ram_memory": ram_memory,
                "api_key": api_key,
                "flow_id": flow_id,
                "flow_url": flow_url
            }
        )
        return self.kube_deploy(yaml)
    
    def delete_flow(
        self,
        deployment_name,
        namespace
    ):
        """Delete a flow deployment within a namespace.
        """
        try:
            # TODO create a CRD for flow deployments so we don't have to delete individual components
            # service
            self.core_api.delete_namespaced_service(name=f"{deployment_name}-service", namespace=namespace)
            # deployment
            client.AppsV1Api().delete_namespaced_deployment(name=f"{deployment_name}", namespace=namespace)
            # ingress
            client.NetworkingV1Api().delete_namespaced_ingress(name=f"{deployment_name}-ingress", namespace=namespace)
            return True
        except Exception as e:
            print(f"Exception when calling CoreV1Api->delete_namespace: {str(e)}")

    def get_storage_usage(self, namespace, target_storages: list=None):

        storages = defaultdict(dict)

        # get pvc statuses
        pvc_list = self.core_api.list_namespaced_persistent_volume_claim(namespace)

        for pvc in pvc_list.items:
            storages[pvc.metadata.name] = {
                "status": pvc.status.phase
            }

        # Fetch metrics
        response = requests.get(f"{LONGHORN_MANAGER_ENDPOINT}/metrics")
        if response.status_code != 200:
            print("Failed to fetch metrics:", response.text)
            exit()

        # Parse metrics to extract longhorn PVC details
        storage_capacity = extract_longhorn_metric_from_prometheus(
            metric_keys=["longhorn_volume_actual_size", "longhorn_volume_capacity_bytes"],
            map_fields={"longhorn_volume_actual_size": "used_capacity", "longhorn_volume_capacity_bytes": "total_capacity"},
            metrics=response.text
        )
        for pvc in storages:
            if pvc not in storage_capacity:
                storage_capacity[pvc] = {"used_capacity": 0, "total_capacity": 0}
            storages[pvc] = {**storages[pvc], **storage_capacity[pvc]}
            
        return {name: data for name, data in storages.items() if target_storages is None or name in target_storages}

    def deploy_agent_builder(
        self,
        deployment_name,
        namespace,
        username,
        password,
        num_cores=1,
        ram_memory="1Gi",
        storage_memory="0.5Gi",
        replicas=1
    ):
        # Deploy a deepsparse model
        yaml = create_agent_builder_deployment_yaml(
            values={
                "deployment_name": deployment_name,
                "namespace": namespace,
                "username": base64.b64encode(username.encode("ascii")).decode("ascii"),
                "password": password,
                "num_cores": num_cores,
                "ram_memory": ram_memory,
                "storage_memory": storage_memory,
                "replicas": replicas
            }
        )
        return self.kube_deploy(yaml)
    
    def delete_agent_builder(
        self,
        deployment_name,
        namespace
    ):
        """Delete an agent builder deployment within a namespace.
        """
        try:
            # TODO create a CRD for flow deployments so we don't have to delete individual components
            # service
            self.core_api.delete_namespaced_service(name=f"{deployment_name}-agent-builder-service", namespace=namespace)
            # deployment
            client.AppsV1Api().delete_namespaced_deployment(name=f"{deployment_name}-agent-builder", namespace=namespace)
            # ingress
            client.NetworkingV1Api().delete_namespaced_ingress(name=f"{deployment_name}-agent-builder-ingress", namespace=namespace)
            # pvc
            self.core_api.delete_namespaced_persistent_volume_claim(name=f"{deployment_name}-agent-builder-pvc", namespace=namespace)
            return True
        except Exception as e:
            print(f"Exception when calling delete agent builder: {str(e)}")
        
    def deploy_generic_model(self, config: str, force_namespace: str=None):
        # Deploy a generic config
        return self.kube_deploy_plus(
            yaml_strs=config,
            force_namespace=force_namespace)

    def find_resources_with_label(self, namespace:str, labels: dict):
        core_api = client.CoreV1Api()
        apps_api = client.AppsV1Api()
        batch_v1_api = client.BatchV1Api()
        #batch_v1beta1_api = client.BatchV1beta1Api()

        resources_found = {}

        resource_types = {
            'pod': core_api.list_namespaced_pod,
            'service': core_api.list_namespaced_service,
            'daemonset': apps_api.list_namespaced_daemon_set,
            'deployment': apps_api.list_namespaced_deployment,
            'replicaset': apps_api.list_namespaced_replica_set,
            'statefulset': apps_api.list_namespaced_stateful_set,
            'job': batch_v1_api.list_namespaced_job,
            'persistentvolumeclaim': core_api.list_namespaced_persistent_volume_claim,
            'secret': core_api.list_namespaced_secret
        }

        label_selector = ",".join(
            [f"{label_key}={label_value}" if label_value is not None else label_key for label_key, label_value in labels.items()]
        )

        for resource_type, list_func in resource_types.items():
            try:
                resources = list_func(namespace, label_selector=label_selector)
                if resources.items:
                    resources_found[resource_type] = {resource.metadata.name: resource.metadata.to_dict() for resource in resources.items}
            except Exception as e:
                print(f"Exception when checking for {resource_type}: {e}")

        return resources_found

    def find_nodeport_url(self, namespace:str, label_key:str, label_value=None):
        """ Termporary Way to find the nodeport url for a service with a given label"""

    
        # pull only the service with the given label
        label_selector = label_key if label_value is None else f"{label_key}={label_value}"

        service_ports = {}        

        resources = self.core_api.list_namespaced_service(namespace, label_selector=label_selector)
        if resources.items:
            for service in resources.items:
                node_ports = []
                if service.spec.type == "NodePort":
                    for port in service.spec.ports:
                        # Check if the port is a NodePort and add it to the list
                        if port.node_port:
                            node_ports.append(port.node_port)
                service_ports[service.metadata.name] = max(node_ports)

        return service_ports
    
    def get_job_info_for_labels(self, labels, namespace, tail_lines=100):
        """Aggregates kubectl describe and kubectl logs when available"""
        job_info = defaultdict(dict)
        try:
            match = self.get_logs_for_labels(
                labels=labels,
                namespace=namespace,
                tail_lines=tail_lines
            )
            for label_match, info in match.items():
                job_info[label_match] = defaultdict(dict)
                for pod_name, logs in info.items():
                    job_info[label_match][pod_name]["logs"] = logs
        except Exception as e:
            print(f"Error in get log for labels: {str(e)}")
            pass
        try:
            match = self.describe_pods_for_labels(
                labels=labels,
                namespace=namespace
            )
            for label_match, descriptions in match.items():
                for pod_name, description in descriptions.items():
                    if pod_name not in job_info[label_match]:
                        job_info[label_match] = {pod_name: {}}
                    job_info[label_match][pod_name]["describe"] = description
        except Exception as e:
            print(f"Error in describe pods for labels: {str(e)}")
            pass

        return job_info


if __name__ == "__main__":
    
    api = KubeAPI(in_cluster=False)

    data = api.helm_show_chart(chart_name="kalavai-templates/llama.cpp")
    print(
        json.dumps(data, indent=2)
    )
