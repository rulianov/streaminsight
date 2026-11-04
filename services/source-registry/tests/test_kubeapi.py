"""KubeApi.apply_livesource must return the stored object even when the kubernetes client returns None for the 201 of an apply-create."""
import unittest

from source_registry.k8s import KubeApi

OBJ = {"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource", "metadata": {"name": "ls-a-1", "uid": "u-1", "resourceVersion": "5"}}


class StubCustom:
    def __init__(self, patch_result):
        self.patch_result, self.gets = patch_result, 0

    def patch_namespaced_custom_object(self, *a, **k):
        return self.patch_result

    def get_namespaced_custom_object(self, *a, **k):
        self.gets += 1
        return OBJ


class KubeApiApplyTests(unittest.TestCase):
    def make(self, patch_result):
        api = KubeApi.__new__(KubeApi)                    # no cluster config in unit tests
        api.custom = StubCustom(patch_result)
        return api

    def test_none_from_a_create_is_read_back(self):
        api = self.make(None)
        self.assertEqual(api.apply_livesource("ns", "ls-a-1", {}, "m")["metadata"]["uid"], "u-1")
        self.assertEqual(api.custom.gets, 1)

    def test_a_returned_object_is_used_as_is(self):
        api = self.make(OBJ)
        self.assertIs(api.apply_livesource("ns", "ls-a-1", {}, "m"), OBJ)
        self.assertEqual(api.custom.gets, 0)


if __name__ == "__main__":
    unittest.main()
