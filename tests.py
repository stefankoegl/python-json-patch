#!/usr/bin/env python

import collections
import contextlib
import copy
import io
import json
import decimal
import doctest
import unittest
import jsonpatch
import jsonpatch_cli
import jsonpointer
import random
import shlex
import sys
import os
import stat
import subprocess
import tempfile
import weakref
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from unittest import mock


class ApplyPatchTestCase(unittest.TestCase):

    def test_operation_iterators_remain_reusable_after_validation(self):
        operations = [
            {'op': 'add', 'path': '/a', 'value': 1},
            {'op': 'replace', 'path': '/a', 'value': 2},
        ]

        class OneShotIterable:
            def __init__(self, ops):
                self.iterator = iter(ops)

            def __iter__(self):
                return self.iterator

        for name, factory in (
            ('iterator', iter),
            ('generator', lambda ops: (op for op in ops)),
            ('one-shot iterable', OneShotIterable),
        ):
            with self.subTest(name=name):
                patch = jsonpatch.JsonPatch(factory(operations))
                self.assertEqual(list(patch), operations)
                self.assertEqual(json.loads(patch.to_string()), operations)
                self.assertEqual(patch.apply({}), {'a': 2})
                self.assertEqual(patch.apply({}), {'a': 2})

    def test_empty_operation_iterator_is_false(self):
        patch = jsonpatch.JsonPatch(iter([]))
        self.assertFalse(patch)
        self.assertEqual(patch.to_string(), '[]')

    def test_invalid_operation_iterator_is_rejected(self):
        operations = iter([
            {'op': 'add', 'path': '/a', 'value': 1},
            {'op': 'not-an-operation', 'path': '/a'},
        ])
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.JsonPatch(operations)

    def test_sequence_operations_preserve_contents(self):
        operations = [{'op': 'add', 'path': '/a', 'value': 1}]
        for sequence in (operations, tuple(operations)):
            with self.subTest(sequence=type(sequence).__name__):
                patch = jsonpatch.JsonPatch(sequence)
                self.assertEqual(list(patch), operations)
                self.assertEqual(patch.apply({}), {'a': 1})

    def test_diff_without_optimization_uses_basic_operations(self):
        documents = [
            ({'old': {'value': 1}}, {'new': {'value': 1}}),
            ([1, 2, 3], [3, 1, 2]),
            ([{'a': 1}, {'b': 2}], [{'b': 2}, {'a': 1}]),
            ({'a/b': [1, 2]}, {'~key': [1, 2]}),
        ]
        for src, dst in documents:
            with self.subTest(src=src, dst=dst):
                original = copy.deepcopy(src)
                patch = jsonpatch.JsonPatch.from_diff(
                    src, dst, optimization=False)
                self.assertTrue(all(operation['op'] in
                                    ('add', 'remove', 'replace')
                                    for operation in patch))
                self.assertEqual(patch.apply(src), dst)
                self.assertEqual(src, original)

    def test_js_file(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'tests.js'), encoding='utf-8') as f:
            tests = json.load(f)
        for test in tests:
            with self.subTest(comment=test.get('comment'), patch=test['patch']):
                if 'error' in test:
                    # json.load keeps only the last of duplicate members, so
                    # the patch of the disabled "duplicate ops" test is valid
                    if test.get('disabled'):
                        continue
                    self.assertRaises(
                        (jsonpatch.JsonPatchException,
                         jsonpointer.JsonPointerException),
                        jsonpatch.apply_patch, test['doc'], test['patch'])
                else:
                    # without 'expected', the patch only has to apply
                    result = jsonpatch.apply_patch(test['doc'], test['patch'])
                    if 'expected' in test:
                        self.assertEqual(result, test['expected'])

    def test_success_if_replaced_dict(self):
        src = [{'a': 1}, {'b': 2}]
        dst = [{'a': 1, 'b': 2}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.apply(src), dst)

    def test_success_if_raise_no_error(self):
        src = [{}]
        dst = [{'key': ''}]
        patch = jsonpatch.make_patch(src, dst)
        patch.apply(src)
        self.assertTrue(True)

    def test_apply_patch_from_string(self):
        obj = {'foo': 'bar'}
        patch = '[{"op": "add", "path": "/baz", "value": "qux"}]'
        res = jsonpatch.apply_patch(obj, patch)
        self.assertTrue(obj is not res)
        self.assertTrue('baz' in res)
        self.assertEqual(res['baz'], 'qux')

    def test_apply_patch_to_copy(self):
        obj = {'foo': 'bar'}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '/baz', 'value': 'qux'}])
        self.assertTrue(obj is not res)

    def test_apply_patch_to_same_instance(self):
        obj = {'foo': 'bar'}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '/baz', 'value': 'qux'}],
                                    in_place=True)
        self.assertTrue(obj is res)

    def test_add_object_key(self):
        obj = {'foo': 'bar'}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '/baz', 'value': 'qux'}])
        self.assertTrue('baz' in res)
        self.assertEqual(res['baz'], 'qux')

    def test_add_array_item(self):
        obj = {'foo': ['bar', 'baz']}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '/foo/1', 'value': 'qux'}])
        self.assertEqual(res['foo'], ['bar', 'qux', 'baz'])

    def test_remove_object_key(self):
        obj = {'foo': 'bar', 'baz': 'qux'}
        res = jsonpatch.apply_patch(obj, [{'op': 'remove', 'path': '/baz'}])
        self.assertTrue('baz' not in res)

    def test_remove_array_item(self):
        obj = {'foo': ['bar', 'qux', 'baz']}
        res = jsonpatch.apply_patch(obj, [{'op': 'remove', 'path': '/foo/1'}])
        self.assertEqual(res['foo'], ['bar', 'baz'])

    def test_remove_invalid_item(self):
        obj = {'foo': ['bar', 'qux', 'baz']}
        with self.assertRaises(jsonpointer.JsonPointerException):
            jsonpatch.apply_patch(obj, [{'op': 'remove', 'path': '/foo/-'}])

    def test_move_copy_from_end_of_list(self):
        # '-' refers to the nonexistent element after the last one, #215
        obj = {'foo': ['bar', 'qux', 'baz']}
        for op in ('move', 'copy'):
            with self.assertRaises(jsonpointer.JsonPointerException):
                jsonpatch.apply_patch(obj, [{'op': op, 'from': '/foo/-', 'path': '/foo/0'}])

    def test_move_copy_from_dash_object_key(self):
        # '-' is an ordinary key in objects
        obj = {'-': 1}
        res = jsonpatch.apply_patch(obj, [{'op': 'copy', 'from': '/-', 'path': '/a'}])
        self.assertEqual(res, {'-': 1, 'a': 1})
        res = jsonpatch.apply_patch(obj, [{'op': 'move', 'from': '/-', 'path': '/a'}])
        self.assertEqual(res, {'a': 1})

    def test_replace_object_key(self):
        obj = {'foo': 'bar', 'baz': 'qux'}
        res = jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '/baz', 'value': 'boo'}])
        self.assertTrue(res['baz'], 'boo')

    def test_replace_object_key_dash(self):
        # '-' only has a special meaning for arrays (#212)
        obj = {'foo': {'-': 'bar', 'baz': 'qux'}}
        res = jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '/foo/-',
                                           'value': 'boo'}])
        self.assertEqual(res, {'foo': {'-': 'boo', 'baz': 'qux'}})

    def test_replace_array_dash(self):
        obj = {'foo': ['bar', 'qux']}
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '/foo/-',
                                         'value': 'boo'}])

    def test_replace_whole_document(self):
        obj = {'foo': 'bar'}
        res = jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '', 'value': {'baz': 'qux'}}])
        self.assertTrue(res['baz'], 'qux')

    def test_add_replace_whole_document(self):
        obj = {'foo': 'bar'}
        new_obj = {'baz': 'qux'}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '', 'value': new_obj}])
        # assertTrue(res, new_obj) passed a dict as the failure message, so this
        # asserted nothing; it is the object-root counterpart of the array-root
        # test below, so it needs to actually compare.
        self.assertEqual(res, new_obj)

    def test_add_replace_whole_document_list_root(self):
        # a whole document pointer resolves to part None, which has to replace
        # the document no matter whether the root is an object or an array
        obj = ['foo', 'bar']
        new_obj = {'baz': 'qux'}
        res = jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '', 'value': new_obj}])
        self.assertEqual(res, new_obj)

    def test_move_whole_document_list_root(self):
        # move and copy reuse AddOperation, so they need the same treatment
        obj = ['foo', 'bar']
        res = jsonpatch.apply_patch(obj, [{'op': 'move', 'from': '/0', 'path': ''}])
        self.assertEqual(res, 'foo')

    def test_copy_whole_document_list_root(self):
        obj = ['foo', 'bar']
        res = jsonpatch.apply_patch(obj, [{'op': 'copy', 'from': '/1', 'path': ''}])
        self.assertEqual(res, 'bar')

    def test_add_whole_document_list_root_raises_no_bare_typeerror(self):
        # a bare TypeError is not part of the documented exception hierarchy, so
        # callers cannot catch it; the sequence branch must not fall through to it
        obj = ['foo', 'bar']
        try:
            jsonpatch.apply_patch(obj, [{'op': 'add', 'path': '', 'value': 'R'}])
        except jsonpatch.JsonPatchException:
            self.fail("root add on an array root should succeed, not raise")
        except TypeError:
            self.fail("root add on an array root raised a bare TypeError")

    def test_whole_document_scalar_root(self):
        # a JSON document can also be a scalar (#213); operations on the whole
        # document have to work on it as on an object or array root
        for obj in (None, True, 5, 1.5, 'foo'):
            with self.subTest(obj=obj):
                for op in ('add', 'replace'):
                    res = jsonpatch.apply_patch(
                        obj, [{'op': op, 'path': '', 'value': {'baz': 'qux'}}])
                    self.assertEqual(res, {'baz': 'qux'})
                for op in ('copy', 'move'):
                    res = jsonpatch.apply_patch(
                        obj, [{'op': op, 'from': '', 'path': ''}])
                    self.assertEqual(res, obj)

    def test_remove_whole_document(self):
        # there would be no document left, whatever the type of the root
        for obj in (None, True, 5, 1.5, 'foo', {'foo': 'bar'}, ['foo']):
            with self.subTest(obj=obj):
                self.assertRaises(jsonpatch.JsonPatchConflict,
                                  jsonpatch.apply_patch,
                                  obj, [{'op': 'remove', 'path': ''}])

    def test_move_whole_document_scalar_root_into_child(self):
        for obj in (None, 5, 'foo'):
            with self.subTest(obj=obj):
                self.assertRaises(jsonpatch.JsonPatchConflict,
                                  jsonpatch.apply_patch,
                                  obj, [{'op': 'move', 'from': '', 'path': '/foo'}])

    def test_replace_array_item(self):
        obj = {'foo': ['bar', 'qux', 'baz']}
        res = jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '/foo/1',
                                           'value': 'boo'}])
        self.assertEqual(res['foo'], ['bar', 'boo', 'baz'])

    def test_apply_does_not_modify_patch(self):
        # applying a patch must not change it, so it can be applied again
        patch_obj = [
            {'op': 'add', 'path': '/foo', 'value': 'bar'},
            {'op': 'add', 'path': '/baz', 'value': [1, 2, 3]},
            {'op': 'remove', 'path': '/baz/1'},
            {'op': 'test', 'path': '/baz', 'value': [1, 3]},
            {'op': 'replace', 'path': '/baz/0', 'value': 42},
            {'op': 'remove', 'path': '/baz/1'},
        ]
        expected_patch = copy.deepcopy(patch_obj)
        patch = jsonpatch.JsonPatch(patch_obj)
        self.assertEqual(patch.apply({}), {'foo': 'bar', 'baz': [42]})
        self.assertEqual(patch.patch, expected_patch)
        self.assertEqual(patch.apply({}), {'foo': 'bar', 'baz': [42]})

    def test_apply_in_place_does_not_modify_patch(self):
        patch_obj = [
            {'op': 'add', 'path': '/foo', 'value': {'bar': [1]}},
            {'op': 'replace', 'path': '/baz', 'value': [2]},
        ]
        expected_patch = copy.deepcopy(patch_obj)
        patch = jsonpatch.JsonPatch(patch_obj)
        doc = {'baz': None}
        patch.apply(doc, in_place=True)
        doc['foo']['bar'].append(3)
        doc['baz'].append(4)
        self.assertEqual(patch.patch, expected_patch)

    def test_replace_whole_document_does_not_share_value(self):
        for op in ('add', 'replace'):
            value = {'foo': [1]}
            res = jsonpatch.apply_patch({}, [{'op': op, 'path': '', 'value': value}])
            res['foo'].append(2)
            self.assertEqual(value, {'foo': [1]})

    def test_move_object_keyerror(self):
        obj = {'foo': {'bar': 'baz'},
               'qux': {'corge': 'grault'}}
        patch_obj = [{'op': 'move', 'from': '/foo/non-existent', 'path': '/qux/thud'}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, obj, patch_obj)

    def test_move_object_key(self):
        obj = {'foo': {'bar': 'baz', 'waldo': 'fred'},
               'qux': {'corge': 'grault'}}
        res = jsonpatch.apply_patch(obj, [{'op': 'move', 'from': '/foo/waldo',
                                           'path': '/qux/thud'}])
        self.assertEqual(res, {'qux': {'thud': 'fred', 'corge': 'grault'},
                               'foo': {'bar': 'baz'}})

    def test_move_array_item(self):
        obj = {'foo': ['all', 'grass', 'cows', 'eat']}
        res = jsonpatch.apply_patch(obj, [{'op': 'move', 'from': '/foo/1', 'path': '/foo/3'}])
        self.assertEqual(res, {'foo': ['all', 'cows', 'eat', 'grass']})

    def test_move_array_item_into_other_item(self):
        # https://github.com/stefankoegl/python-json-patch/issues/214
        # "from" is a proper prefix of "path", which RFC 6902, 4.4 forbids,
        # even though "path" is inside the other item once "from" is removed
        for obj, path in [([{"foo": []}, {"bar": []}], "/0/bar/0"),
                          ([[], []], "/0/0")]:
            saved = copy.deepcopy(obj)
            patch = [{"op": "move", "from": "/0", "path": path}]
            self.assertRaises(jsonpatch.JsonPatchConflict,
                              jsonpatch.apply_patch, obj, patch)
            self.assertEqual(obj, saved)

    def test_copy_object_keyerror(self):
        obj = {'foo': {'bar': 'baz'},
               'qux': {'corge': 'grault'}}
        patch_obj = [{'op': 'copy', 'from': '/foo/non-existent', 'path': '/qux/thud'}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, obj, patch_obj)

    def test_copy_object_key(self):
        obj = {'foo': {'bar': 'baz', 'waldo': 'fred'},
               'qux': {'corge': 'grault'}}
        res = jsonpatch.apply_patch(obj, [{'op': 'copy', 'from': '/foo/waldo',
                                           'path': '/qux/thud'}])
        self.assertEqual(res, {'qux': {'thud': 'fred', 'corge': 'grault'},
                               'foo': {'bar': 'baz', 'waldo': 'fred'}})

    def test_copy_array_item(self):
        obj = {'foo': ['all', 'grass', 'cows', 'eat']}
        res = jsonpatch.apply_patch(obj, [{'op': 'copy', 'from': '/foo/1', 'path': '/foo/3'}])
        self.assertEqual(res, {'foo': ['all', 'grass', 'cows', 'grass', 'eat']})

    def test_copy_mutable(self):
        """ test if mutable objects (dicts and lists) are copied by value """
        obj = {'foo': [{'bar': 42}, {'baz': 3.14}], 'boo': []}
        # copy object somewhere
        res = jsonpatch.apply_patch(obj, [{'op': 'copy', 'from': '/foo/0', 'path': '/boo/0'}])
        self.assertEqual(res, {'foo': [{'bar': 42}, {'baz': 3.14}], 'boo': [{'bar': 42}]})
        # modify original object
        res = jsonpatch.apply_patch(res, [{'op': 'add', 'path': '/foo/0/zoo', 'value': 255}])
        # check if that didn't modify the copied object
        self.assertEqual(res['boo'], [{'bar': 42}])

    def test_copy_document_into_object(self):
        for in_place in (False, True):
            obj = {'foo': [1]}
            res = jsonpatch.apply_patch(
                obj, [{'op': 'copy', 'from': '', 'path': '/snapshot'}],
                in_place=in_place)
            self.assertEqual(res, {'foo': [1], 'snapshot': {'foo': [1]}})
            self.assertEqual(res is obj, in_place)
            res['foo'].append(2)
            self.assertEqual(res['snapshot'], {'foo': [1]})
            if not in_place:
                self.assertEqual(obj, {'foo': [1]})

    def test_copy_document_into_array(self):
        for in_place in (False, True):
            obj = [[1]]
            res = jsonpatch.apply_patch(
                obj, [{'op': 'copy', 'from': '', 'path': '/-'}],
                in_place=in_place)
            self.assertEqual(res, [[1], [[1]]])
            self.assertEqual(res is obj, in_place)
            res[0].append(2)
            self.assertEqual(res[1], [[1]])
            if not in_place:
                self.assertEqual(obj, [[1]])

    def test_copy_document_to_itself(self):
        obj = {'foo': [1]}
        res = jsonpatch.apply_patch(
            obj, [{'op': 'copy', 'from': '', 'path': ''}], in_place=True)
        self.assertEqual(res, obj)
        res['foo'].append(2)
        self.assertEqual(obj, {'foo': [1]})

    def test_test_success(self):
        obj = {'baz': 'qux', 'foo': ['a', 2, 'c']}
        jsonpatch.apply_patch(obj, [{'op': 'test', 'path': '/baz', 'value': 'qux'},
                                    {'op': 'test', 'path': '/foo/1', 'value': 2}])

    def test_test_whole_obj(self):
        obj = {'baz': 1}
        jsonpatch.apply_patch(obj, [{'op': 'test', 'path': '', 'value': obj}])

    def test_test_error(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.JsonPatchTestFailed,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'path': '/bar', 'value': 'bar'}])

    def test_test_compares_unicode_strings_exactly(self):
        composed = '\u00e9'
        decomposed = 'e\u0301'
        for actual, expected in (
                (composed, decomposed),
                ([composed], [decomposed]),
                ({'name': composed}, {'name': decomposed})):
            with self.subTest(actual=actual):
                doc = {'value': actual, 'updated': False}
                matching = [{'op': 'test', 'path': '/value', 'value': actual}]
                self.assertEqual(jsonpatch.apply_patch(doc, matching), doc)

                patch = [
                    {'op': 'test', 'path': '/value', 'value': expected},
                    {'op': 'replace', 'path': '/updated', 'value': True},
                ]
                with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                    jsonpatch.apply_patch(doc, patch, in_place=True)
                self.assertEqual(doc, {'value': actual, 'updated': False})

    def test_test_numbers_by_value(self):
        obj = {'a': 1, 'b': [0.0], 'c': {'d': 2}}
        jsonpatch.apply_patch(obj, [{'op': 'test', 'path': '/a', 'value': 1.0},
                                    {'op': 'test', 'path': '/b', 'value': [0]},
                                    {'op': 'test', 'path': '/c', 'value': {'d': 2.0}}])

    def test_test_literals_differ_from_numbers(self):
        # RFC 6902, 4.6: true and false are only equal to themselves, #216
        for doc, value in [({'a': 1}, True),
                           ({'a': [1]}, [True]),
                           ({'a': {'a': 0}}, {'a': False}),
                           ({'a': True}, 1),
                           ({'a': False}, 0)]:
            with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                jsonpatch.apply_patch(
                    doc, [{'op': 'test', 'path': '/a', 'value': value}])

    def test_test_read_only_mapping_preserves_boolean_types(self):
        for mapping_type in (dict, MappingProxyType):
            for nested in (False, True):
                for actual, expected in ((True, 1), (False, 0),
                                         (1, True), (0, False)):
                    with self.subTest(mapping_type=mapping_type, nested=nested,
                                      actual=actual, expected=expected):
                        mapping = mapping_type({'a': actual})
                        doc = {'nested': mapping} if nested else mapping
                        path = '/nested' if nested else ''
                        original = json.dumps(doc, default=dict)
                        patch = [{'op': 'test', 'path': path,
                                  'value': {'a': expected}}]

                        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                            jsonpatch.apply_patch(doc, patch, in_place=True)

                        self.assertEqual(json.dumps(doc, default=dict), original)
                        if nested:
                            self.assertIs(doc['nested'], mapping)

    def test_test_nested_read_only_mapping_preserves_boolean_types(self):
        documents = [
            ({'nested': MappingProxyType({'a': True})},
             {'nested': {'a': 1}}),
            ([MappingProxyType({'a': False})], [{'a': 0}]),
            (MappingProxyType({'nested': [True]}), {'nested': [1]}),
        ]
        for doc, value in documents:
            with self.subTest(doc=doc, value=value):
                original = json.dumps(doc, default=dict)
                with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                    jsonpatch.apply_patch(
                        doc, [{'op': 'test', 'path': '', 'value': value}],
                        in_place=True)
                self.assertEqual(json.dumps(doc, default=dict), original)

    def test_test_read_only_mapping_success_preserves_input(self):
        for mapping_type in (dict, MappingProxyType):
            for nested in (False, True):
                for actual, expected in ((1, 1.0), (1.0, 1), (True, True),
                                         (False, False), (None, None)):
                    with self.subTest(mapping_type=mapping_type, nested=nested,
                                      actual=actual, expected=expected):
                        mapping = mapping_type({'a': actual})
                        doc = {'nested': mapping} if nested else mapping
                        path = '/nested' if nested else ''
                        original = json.dumps(doc, default=dict)
                        result = jsonpatch.apply_patch(
                            doc, [{'op': 'test', 'path': path,
                                   'value': {'a': expected}}], in_place=True)

                        self.assertIs(result, doc)
                        self.assertEqual(json.dumps(doc, default=dict), original)
                        if nested:
                            self.assertIs(result['nested'], mapping)

    def test_test_read_only_sequences_preserve_boolean_types(self):
        for actual_type in (list, tuple):
            for expected_type in (list, tuple):
                for nested in (False, True):
                    for actual, expected in ((True, 1), (False, 0),
                                             (1, True), (0, False)):
                        with self.subTest(actual_type=actual_type,
                                          expected_type=expected_type,
                                          nested=nested, actual=actual,
                                          expected=expected):
                            sequence = actual_type([actual])
                            doc = {'nested': sequence} if nested else sequence
                            path = '/nested' if nested else ''
                            original = json.dumps(doc)
                            patch = [{'op': 'test', 'path': path,
                                      'value': expected_type([expected])}]

                            with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                                jsonpatch.apply_patch(doc, patch, in_place=True)

                            self.assertEqual(json.dumps(doc), original)
                            if nested:
                                self.assertIs(doc['nested'], sequence)

    def test_test_read_only_sequence_success_preserves_input(self):
        for actual_type in (list, tuple):
            for expected_type in (list, tuple):
                for nested in (False, True):
                    for actual, expected in ((1, 1.0), (1.0, 1), (True, True),
                                             (False, False), (None, None)):
                        with self.subTest(actual_type=actual_type,
                                          expected_type=expected_type,
                                          nested=nested, actual=actual,
                                          expected=expected):
                            sequence = actual_type([actual])
                            doc = {'nested': sequence} if nested else sequence
                            path = '/nested' if nested else ''
                            original = json.dumps(doc)
                            patch = [{'op': 'test', 'path': path,
                                      'value': expected_type([expected])}]

                            result = jsonpatch.apply_patch(doc, patch, in_place=True)

                            self.assertIs(result, doc)
                            self.assertEqual(json.dumps(doc), original)
                            if nested:
                                self.assertIs(doc['nested'], sequence)

    def test_test_custom_read_only_sequences(self):
        class FrozenSequence(Sequence):
            def __init__(self, values):
                self.values = tuple(values)

            def __getitem__(self, index):
                return self.values[index]

            def __len__(self):
                return len(self.values)

        def snapshot(value):
            return json.dumps(value, default=lambda value:
                              dict(value) if isinstance(value, Mapping)
                              else list(value))

        cases = [
            (FrozenSequence([True]), [1], False),
            ([True], FrozenSequence([1]), False),
            (FrozenSequence([1]), [1.0], True),
            ([True], FrozenSequence([True]), True),
            (FrozenSequence([]), (), True),
            (FrozenSequence([{'a': (True,)}]), [{'a': [True]}], True),
            (FrozenSequence([MappingProxyType({'a': (True,)})]),
             [{'a': [1]}], False),
            ([{'a': FrozenSequence([False])}], ({'a': (0,)},), False),
        ]
        for doc, value, succeeds in cases:
            with self.subTest(doc=doc, value=value):
                original, original_value = snapshot(doc), snapshot(value)
                patch = [{'op': 'test', 'path': '', 'value': value}]
                if succeeds:
                    self.assertIs(jsonpatch.apply_patch(
                        doc, patch, in_place=True), doc)
                else:
                    with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                        jsonpatch.apply_patch(doc, patch, in_place=True)
                self.assertEqual(snapshot(doc), original)
                self.assertEqual(snapshot(value), original_value)

    def test_test_read_only_sequence_contents_and_lengths(self):
        for doc, value in [
            ((True,), (1,)),
            (({'a': (False,)},), [{'a': [0]}]),
            ((), [1]),
            ((1,), [1, 2]),
            ((1, 2), [2, 1]),
        ]:
            with self.subTest(doc=doc, value=value):
                with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                    jsonpatch.apply_patch(
                        doc, [{'op': 'test', 'path': '', 'value': value}],
                        in_place=True)

    def test_test_strings_and_bytes_remain_scalar(self):
        for doc, value, succeeds in [
            ('', '', True),
            ('text', 'text', True),
            (b'', b'', True),
            (b'bytes', b'bytes', True),
            ('text', 'next', False),
            (b'bytes', b'other', False),
            ('text', ('t', 'e', 'x', 't'), False),
            (('t', 'e', 'x', 't'), 'text', False),
            (b'12', (49, 50), False),
            ((49, 50), b'12', False),
        ]:
            with self.subTest(doc=doc, value=value):
                patch = [{'op': 'test', 'path': '', 'value': value}]
                if succeeds:
                    self.assertIs(jsonpatch.apply_patch(
                        doc, patch, in_place=True), doc)
                else:
                    with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                        jsonpatch.apply_patch(doc, patch, in_place=True)

    def test_test_not_existing(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.JsonPatchTestFailed,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'path': '/baz', 'value': 'bar'}])

    def test_forgetting_surrounding_list(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.InvalidJsonPatch,
                          jsonpatch.apply_patch,
                          obj, {'op': 'test', 'path': '/bar'})

    def test_test_noval_existing(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.InvalidJsonPatch,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'path': '/bar'}])

    def test_test_noval_not_existing(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.JsonPatchTestFailed,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'path': '/baz'}])

    def test_test_noval_not_existing_nested(self):
        obj = {'bar': {'qux': 2}}
        self.assertRaises(jsonpatch.JsonPatchTestFailed,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'path': '/baz/qx'}])

    def test_unrecognized_element(self):
        obj = {'foo': 'bar', 'baz': 'qux'}
        res = jsonpatch.apply_patch(obj, [{'op': 'replace', 'path': '/baz', 'value': 'boo', 'foo': 'ignore'}])
        self.assertTrue(res['baz'], 'boo')

    def test_append(self):
        obj = {'foo': [1, 2]}
        res = jsonpatch.apply_patch(obj, [
                {'op': 'add', 'path': '/foo/-', 'value': 3},
                {'op': 'add', 'path': '/foo/-', 'value': 4},
            ])
        self.assertEqual(res['foo'], [1, 2, 3, 4])

    def test_add_missing_path(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.InvalidJsonPatch,
                          jsonpatch.apply_patch,
                          obj, [{'op': 'test', 'value': 'bar'}])

    def test_path_with_null_value(self):
        obj = {'bar': 'qux'}
        self.assertRaises(jsonpatch.InvalidJsonPatch,
                          jsonpatch.apply_patch,
                          obj, '[{"op": "add", "path": null, "value": "bar"}]')


class EqualityTestCase(unittest.TestCase):

    def test_patch_equality(self):
        patch1 = jsonpatch.JsonPatch([{"op": "add", "path": "/a/b/c", "value": "foo"}])
        patch2 = jsonpatch.JsonPatch([{"path": "/a/b/c", "op": "add", "value": "foo"}])
        self.assertEqual(patch1, patch2)

    def test_patch_unequal(self):
        patch1 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/test'}])
        patch2 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/test1'}])
        self.assertNotEqual(patch1, patch2)

    def test_patch_unequal_literal_and_number(self):
        # the patches behave differently, #216
        patch1 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/a', 'value': 1}])
        patch2 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/a', 'value': True}])
        self.assertNotEqual(patch1, patch2)

    def test_patch_equal_numbers_by_value(self):
        patch1 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/a', 'value': [1]}])
        patch2 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/a', 'value': [1.0]}])
        self.assertEqual(patch1, patch2)

    def test_patch_hash_equality(self):
        patch1 = jsonpatch.JsonPatch([{"op": "add", "path": "/a/b/c", "value": "foo"}])
        patch2 = jsonpatch.JsonPatch([{"path": "/a/b/c", "op": "add", "value": "foo"}])
        self.assertEqual(hash(patch1), hash(patch2))

    def test_patch_hash_unequal(self):
        patch1 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/test'}])
        patch2 = jsonpatch.JsonPatch([{'op': 'test', 'path': '/test1'}])
        self.assertNotEqual(hash(patch1), hash(patch2))

    def test_patch_hash_container_values(self):
        for value in ([], {}, [1, {'b': []}], {'b': [1]}):
            patch1 = jsonpatch.JsonPatch([{'op': 'add', 'path': '/a', 'value': value}])
            patch2 = jsonpatch.JsonPatch([{'op': 'add', 'path': '/a', 'value': copy.deepcopy(value)}])
            self.assertEqual(hash(patch1), hash(patch2))
            self.assertEqual(len({patch1, patch2}), 1)

    def test_patch_hash_ignored_container_member(self):
        # members an operation doesn't use are ignored, whatever their value
        patch = jsonpatch.JsonPatch([{'op': 'add', 'path': '/a', 'value': 1, 'from': []}])
        self.assertIn(patch, {patch})

    def test_patch_neq_other_objs(self):
        p = [{'op': 'test', 'path': '/test'}]
        patch = jsonpatch.JsonPatch(p)
        # a patch will always compare not-equal to objects of other types
        self.assertFalse(patch == p)
        self.assertFalse(patch == None)  # noqa: E711, tests __eq__

        # also a patch operation will always compare
        # not-equal to objects of other types
        op = jsonpatch.PatchOperation(p[0])
        self.assertFalse(op == p[0])
        self.assertFalse(op == None)  # noqa: E711, tests __eq__

    def test_str(self):
        patch_obj = [{"op": "add", "path": "/child", "value": {"grandchild": {}}}]
        patch = jsonpatch.JsonPatch(patch_obj)

        self.assertEqual(json.dumps(patch_obj), str(patch))
        self.assertEqual(json.dumps(patch_obj), patch.to_string())


def custom_types_dumps(obj):
    def default(obj):
        if isinstance(obj, decimal.Decimal):
            return {'__decimal__': str(obj)}
        raise TypeError('Unknown type')

    return json.dumps(obj, default=default)


def custom_types_loads(obj):
    def as_decimal(dct):
        if '__decimal__' in dct:
            return decimal.Decimal(dct['__decimal__'])
        return dct

    return json.loads(obj, object_hook=as_decimal)


class CustomTypesJsonPatch(jsonpatch.JsonPatch):
    @staticmethod
    def json_dumper(obj):
        return custom_types_dumps(obj)

    @staticmethod
    def json_loader(obj):
        return custom_types_loads(obj)


class MakePatchTestCase(unittest.TestCase):

    def test_generated_values_do_not_alias_target(self):
        documents = [
            ({}, {'a': {'nested': [1]}}),
            ({'a': 0}, {'a': {'nested': [1]}}),
            ([], [{'nested': [1]}]),
            ([0], [{'nested': [1]}]),
            (None, {'a': {'nested': [1]}}),
        ]
        for src, dst in documents:
            for optimization in (True, False):
                with self.subTest(src=src, optimization=optimization):
                    target = copy.deepcopy(dst)
                    patch = jsonpatch.JsonPatch.from_diff(
                        src, target, optimization=optimization)
                    serialized = patch.to_string()
                    value = target[0] if isinstance(target, list) else target['a']
                    value['nested'].append(2)

                    self.assertEqual(patch.to_string(), serialized)
                    self.assertEqual(patch.apply(src), dst)

    def test_editing_generated_values_does_not_change_target(self):
        for src in ({}, {'a': 0}):
            with self.subTest(src=src):
                dst = {'a': {'nested': [1]}}
                patch = jsonpatch.make_patch(src, dst)
                patch.patch[0]['value']['nested'].append(2)
                self.assertEqual(dst, {'a': {'nested': [1]}})
                self.assertEqual(patch.apply(src), {'a': {'nested': [1, 2]}})

    def test_apply_patch_to_copy(self):
        src = {'foo': 'bar', 'boo': 'qux'}
        dst = {'baz': 'qux', 'foo': 'boo'}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertTrue(src is not res)

    def test_apply_patch_to_same_instance(self):
        src = {'foo': 'bar', 'boo': 'qux'}
        dst = {'baz': 'qux', 'foo': 'boo'}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src, in_place=True)
        self.assertTrue(src is res)

    def test_objects(self):
        src = {'foo': 'bar', 'boo': 'qux'}
        dst = {'baz': 'qux', 'foo': 'boo'}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_arrays(self):
        src = {'numbers': [1, 2, 3], 'other': [1, 3, 4, 5]}
        dst = {'numbers': [1, 3, 4, 5], 'other': [1, 3, 4]}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_complex_object(self):
        src = {'data': [
            {'foo': 1}, {'bar': [1, 2, 3]}, {'baz': {'1': 1, '2': 2}}
        ]}
        dst = {'data': [
            {'foo': [42]}, {'bar': []}, {'baz': {'boo': 'oom!'}}
        ]}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_array_add_remove(self):
        # see https://github.com/stefankoegl/python-json-patch/issues/4
        src = {'numbers': [], 'other': [1, 5, 3, 4]}
        dst = {'numbers': [1, 3, 4, 5], 'other': []}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_add_nested(self):
        # see http://tools.ietf.org/html/draft-ietf-appsawg-json-patch-03#appendix-A.10
        src = {"foo": "bar"}
        patch_obj = [{"op": "add", "path": "/child", "value": {"grandchild": {}}}]
        res = jsonpatch.apply_patch(src, patch_obj)
        expected = {"foo": "bar",
                    "child": {"grandchild": {}}
                    }
        self.assertEqual(expected, res)

    def test_should_just_add_new_item_not_rebuild_all_list(self):
        src = {'foo': [1, 2, 3]}
        dst = {'foo': [3, 1, 2, 3]}
        patch = list(jsonpatch.make_patch(src, dst))
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0]['op'], 'add')
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_escape(self):
        src = {"x/y": 1}
        dst = {"x/y": 2}
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual([{"path": "/x~1y", "value": 2, "op": "replace"}], patch.patch)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_issue_94(self):
        """Keys containing '/' or '~' are escaped as defined in RFC 6901."""
        src = {}
        dst = {'/fields/test': '123456', 'a~b': 1}
        patch = jsonpatch.make_patch(src, dst)
        paths = sorted(op['path'] for op in patch)
        self.assertEqual(paths, ['/a~0b', '/~1fields~1test'])
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_root_list(self):
        """ Test making and applying a patch of the root is a list """
        src = [{'foo': 'bar', 'boo': 'qux'}]
        dst = [{'baz': 'qux', 'foo': 'boo'}]
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_make_patch_unicode(self):
        """ Test if unicode keys and values are handled correctly """
        src = {}
        dst = {'\xee': '\xee'}
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_issue40(self):
        """ Tests an issue in _split_by_common_seq reported in #40 """

        src = [8, 7, 2, 1, 0, 9, 4, 3, 5, 6]
        dest = [7, 2, 1, 0, 9, 4, 3, 6, 5, 8]
        jsonpatch.make_patch(src, dest)

    def test_issue76(self):
        """ Make sure op:remove does not include a 'value' field """

        src = {"name": "fred", "friend": "barney", "spouse": "wilma"}
        dst = {"name": "fred", "spouse": "wilma"}
        expected = [{"path": "/friend", "op": "remove"}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.patch, expected)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_json_patch(self):
        old = {
            'queue': {'teams_out': [{'id': 3, 'reason': 'If tied'}, {'id': 5, 'reason': 'If tied'}]},
        }
        new = {
            'queue': {'teams_out': [{'id': 5, 'reason': 'If lose'}]}
        }
        patch = jsonpatch.make_patch(old, new)
        new_from_patch = jsonpatch.apply_patch(old, patch)
        self.assertEqual(new, new_from_patch)

    def test_arrays_one_element_sequences(self):
        """ Tests the case of multiple common one element sequences inside an array """
        # see https://github.com/stefankoegl/python-json-patch/issues/30#issuecomment-155070128
        src = [1, 2, 3]
        dst = [3, 1, 4, 2]
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_list_in_dict(self):
        """ Test patch creation with a list within a dict, as reported in #74

        https://github.com/stefankoegl/python-json-patch/issues/74 """
        old = {'key': [{'someNumber': 0, 'someArray': [1, 2, 3]}]}
        new = {'key': [{'someNumber': 0, 'someArray': [1, 2, 3, 4]}]}
        patch = jsonpatch.make_patch(old, new)
        new_from_patch = jsonpatch.apply_patch(old, patch)
        self.assertEqual(new, new_from_patch)

    def test_nested(self):
        """ Patch creation with nested dicts, as reported in #41

        https://github.com/stefankoegl/python-json-patch/issues/41 """
        old = {'school': {'names': ['Kevin', 'Carl']}}
        new = {'school': {'names': ['Carl', 'Kate', 'Kevin', 'Jake']}}
        patch = jsonpatch.JsonPatch.from_diff(old, new)
        new_from_patch = jsonpatch.apply_patch(old, patch)
        self.assertEqual(new, new_from_patch)

    def test_move_from_numeric_to_alpha_dict_key(self):
        # https://github.com/stefankoegl/python-json-patch/issues/97
        src = {'13': 'x'}
        dst = {'A': 'a', 'b': 'x'}
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_issue90(self):
        """In JSON 1 is different from True even though in python 1 == True"""
        src = {'A': 1}
        dst = {'A': True}
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)
        self.assertIsInstance(res['A'], bool)

    def test_issue91(self):
        """Removing duplicate dicts from a list; the patch applies to src only"""
        src = {'foo': [{'baz': 2}, {'bar': 1}, {'bar': 1}]}
        dst = {'foo': [{'baz': 2}]}
        patch = jsonpatch.JsonPatch.from_diff(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)
        self.assertEqual(src, {'foo': [{'baz': 2}, {'bar': 1}, {'bar': 1}]})
        # the patch transforms src into dst, so it can't be applied to dst
        self.assertRaises(jsonpatch.JsonPatchConflict, patch.apply, dst)

    def test_issue129(self):
        """In JSON 1 is different from True even though in python 1 == True Take Two"""
        src = {'A': {'D': 1.0}, 'B': {'E': 'a'}}
        dst = {'A': {'C': 'a'}, 'B': {'C': True}}
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)
        self.assertIsInstance(res['B']['C'], bool)

    def test_issue103(self):
        """In JSON 1 is different from 1.0 even though in python 1 == 1.0"""
        src = {'A': 1}
        dst = {'A': 1.0}
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)
        self.assertIsInstance(res['A'], float)

    def test_issue180(self):
        """In JSON 1 is different from True in list items even though in python 1 == True"""
        src = {'aaa': [1, 1, 1]}
        dst = {'aaa': [1, True, True]}
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)
        self.assertIsInstance(res['aaa'][1], bool)
        self.assertIsInstance(res['aaa'][2], bool)

    def test_move_only_values_equal_in_json(self):
        """[1] and [true] are equal in Python, so the diff moved one to where
        the other belongs"""
        cases = [
            ([[1], [2], [3]], [[2], [3], [True]]),
            ([{'a': 1}, 2], [2, {'a': True}]),
            ({'a': [1]}, {'b': [True]}),
            ({'a': {'x': 1}}, {'b': {'x': True}}),
            ([[1], 0], [0, [True]]),
            ({'a': [1]}, {'b': [1.0]}),
            ({'a': 0.0}, {'b': -0.0}),
            # member names that are not strings are serialized, too
            ({'a': {1: 'v'}}, {'b': {True: 'v'}}),
        ]
        for src, dst in cases:
            with self.subTest(src=src, dst=dst):
                patch = jsonpatch.make_patch(src, dst)
                res = patch.apply(src)
                self.assertEqual(json.dumps(res), json.dumps(dst))

    def test_changed_member_with_non_string_name_is_rejected(self):
        """A path can't refer to such a member: '/1' is the member '1', so
        the patch did not apply to src, or added a member '1' to it"""
        cases = [
            ({1: 'a'}, {1: 'b'}),
            ({1: 'a'}, {}),
            ({}, {1: 'a'}),
            ({1: 'a'}, {1: 'a', 2: 'b'}),
            ({1: 'a'}, {'1': 'a'}),
            ({None: 1}, {None: 2}),
            ({True: 1}, {True: 2}),
            ({1.5: 1}, {1.5: 2}),
            ({(1, 2): 1}, {(1, 2): 2}),
            # inside of such a member
            ({1: {'a': 1}}, {1: {'a': 2}}),
            ({1: [1, 2]}, {1: [1, 2, 3]}),
            ({'a': [{1: 'a'}]}, {'a': [{1: 'b'}]}),
            # moved from or to such a member
            ({'a': {1: [1, 2]}}, {'a': {}, 'b': [1, 2]}),
            ({'a': {}, 'b': [1, 2]}, {'a': {1: [1, 2]}}),
        ]
        for src, dst in cases:
            for kwargs in ({}, {'optimization': False},
                           {'generate_test_ops': True}):
                with self.subTest(src=src, dst=dst, **kwargs):
                    with self.assertRaises(TypeError) as caught:
                        jsonpatch.JsonPatch.from_diff(src, dst, **kwargs)
                    self.assertIn('not a string', str(caught.exception))
        with self.assertRaises(TypeError) as caught:
            jsonpatch.make_patch({1: 'a'}, {1: 'b'})
        self.assertIn('object member 1:', str(caught.exception))
        with self.assertRaises(TypeError):
            jsonpatch.JsonPatchWithAppend.from_diff({1: 'a'}, {1: 'ab'})

    def test_non_string_member_names_differ_from_strings(self):
        name = jsonpatch._member_name(1)
        self.assertTrue(name != '1')
        self.assertFalse(name == '1')
        self.assertFalse(name != jsonpatch._member_name(1))
        self.assertEqual(hash(name), hash(jsonpatch._member_name(1)))
        self.assertEqual(jsonpatch._member_name('a'), 'a')

    def test_unchanged_member_with_non_string_name_is_accepted(self):
        cases = [
            ({1: 'a'}, {1: 'a'}),
            ({1: 'a', 'b': 0}, {1: 'a', 'b': 1}),
            ({1: {2: [3]}, 'b': 0}, {1: {2: [3]}, 'c': 0}),
            ([{None: 1}, 2], [2, {None: 1}]),
            # members of values that are added, removed or moved as a whole
            ({}, {'a': {1: 'a'}}),
            ({'a': {1: 'a'}}, {}),
            ({'a': {1: 'a'}}, {'b': {1: 'a'}}),
            ([1, 2], [1, {3: 4}, 2]),
            ({'a': 1}, {'a': {1: 'a'}}),
            # the member '1' is not the member 1
            ({1: 'a', '1': 'b'}, {1: 'a', '1': 'c'}),
            ({1: 'a', '1': 'b'}, {1: 'a'}),
        ]
        for src, dst in cases:
            for optimization in (True, False):
                with self.subTest(src=src, dst=dst, optimization=optimization):
                    original = copy.deepcopy(src)
                    patch = jsonpatch.JsonPatch.from_diff(
                        src, dst, optimization=optimization)
                    self.assertEqual(patch.apply(src), dst)
                    self.assertEqual(src, original)
                    for operation in patch:
                        self.assertIs(type(operation['path']), str)

    def test_move_only_values_equal_in_given_dumps(self):
        """The given dumps decides which values are the same"""
        src = {'a': decimal.Decimal('1.0')}
        dst = {'b': decimal.Decimal('1.00')}
        patch = jsonpatch.JsonPatch.from_diff(
            src, dst, dumps=custom_types_dumps)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(str(res['b']), '1.00')

    def test_values_dumps_cannot_serialize(self):
        """Such values can be added, removed and moved, as they need not be
        compared"""
        value = decimal.Decimal('1.5')
        cases = [
            ({}, {'a': value}),
            ([1], [1, value]),
            ({'a': [value]}, {}),
            ({'a': value}, {'b': value}),
        ]
        for src, dst in cases:
            with self.subTest(src=src, dst=dst):
                patch = jsonpatch.make_patch(src, dst)
                self.assertEqual(patch.apply(src), dst)
        self.assertEqual(jsonpatch.make_patch(*cases[-1]).patch,
                         [{'op': 'move', 'from': '/a', 'path': '/b'}])

    def test_values_that_contain_themselves(self):
        """dumps cannot serialize them either, but they can still be added,
        removed and moved"""
        value = []
        value.append(value)
        patch = jsonpatch.make_patch({}, {'a': value}).patch
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0]['op'], 'add')
        self.assertEqual(patch[0]['path'], '/a')
        copied = patch[0]['value']
        self.assertIsNot(copied, value)
        self.assertIs(copied[0], copied)
        self.assertEqual(jsonpatch.make_patch({'a': [value]}, {'a': []}).patch,
                         [{'op': 'remove', 'path': '/a/0'}])
        self.assertEqual(jsonpatch.make_patch({'a': value}, {'b': value}).patch,
                         [{'op': 'move', 'from': '/a', 'path': '/b'}])

    def test_issue119(self):
        """Make sure it avoids casting numeric str dict key to int"""
        src = [{'foobar': {'1': ['lettuce', 'cabbage', 'bok choy', 'broccoli'],
                           '3': ['ibex'],
                           '2': ['apple'],
                           '5': [],
                           '4': ['gerenuk', 'duiker'],
                           '10_1576156603109': [],
                           '6': [],
                           '8_1572034252560': ['thompson', 'gravie', 'mango', 'coconut'],
                           '7_1572034204585': []}},
               {'foobar': {'description': '', 'title': ''}}]
        dst = [{'foobar': {'9': ['almond'], '10': 'yes', '12': '', '16_1598876845275': [], '7': ['pecan']}},
               {'foobar': {'1': ['lettuce', 'cabbage', 'bok choy', 'broccoli'],
                           '3': ['ibex'],
                           '2': ['apple'],
                           '5': [],
                           '4': ['gerenuk', 'duiker'],
                           '10_1576156603109': [],
                           '6': [],
                           '8_1572034252560': ['thompson', 'gravie', 'mango', 'coconut'],
                           '7_1572034204585': []}},
               {'foobar': {'description': '', 'title': ''}}]
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_issue120(self):
        """Make sure it avoids casting numeric str dict key to int"""
        src = [{'foobar': {'821b7213_b9e6_2b73_2e9c_cf1526314553': ['Open Work'],
                           '6e3d1297_0c5a_88f9_576b_ad9216611c94': ['Many Things'],
                           '1987bcf0_dc97_59a1_4c62_ce33e51651c7': ['Product']}},
               {'foobar': {'2a7624e_0166_4d75_a92c_06b3f': []}},
               {'foobar': {'10': [],
                           '11': ['bee',
                                  'ant',
                                  'wasp'],
                           '13': ['phobos',
                                  'titan',
                                  'gaea'],
                '14': [],
                '15': 'run3',
                '16': 'service',
                '2': ['zero', 'enable']}}]
        dst = [{'foobar': {'1': [], '2': []}},
               {'foobar': {'821b7213_b9e6_2b73_2e9c_cf1526314553': ['Open Work'],
                           '6e3d1297_0c5a_88f9_576b_ad9216611c94': ['Many Things'],
                           '1987bcf0_dc97_59a1_4c62_ce33e51651c7': ['Product']}},
               {'foobar': {'2a7624e_0166_4d75_a92c_06b3f': []}},
               {'foobar': {'b238d74d_dcf4_448c_9794_c13a2f7b3c0a': [],
                           'dcb0387c2_f7ae_b8e5bab_a2b1_94deb7c': []}},
               {'foobar': {'10': [],
                           '11': ['bee',
                                  'ant',
                                  'fly'],
                           '13': ['titan',
                                  'phobos',
                                  'gaea'],
                           '14': [],
                           '15': 'run3',
                           '16': 'service',
                           '2': ['zero', 'enable']}}
               ]
        patch = jsonpatch.make_patch(src, dst)
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_issue_160(self):
        """A value moved from an array into an object is taken from where it
        is after the operations before the move, whatever the key order."""
        old = {'a': [{'id': [1]}, {'id': [2]}], 'b': [{'id': 5}]}
        new = {'a': [{'id': []}, {'id': [1]}], 'b': [{'id': 5, 'newKey': 2}]}
        patch = jsonpatch.make_patch(old, new)
        result = jsonpatch.apply_patch(old, patch)
        self.assertEqual(result, new)

        old = dict(reversed(old.items()))
        patch = jsonpatch.make_patch(old, new)
        result = jsonpatch.apply_patch(old, patch)
        self.assertEqual(result, new)

    def test_issue_138(self):
        """
        Operations between a removal and the move that replaces it should be
        adjusted to the removal happening later.
        """
        old = [
            {"x": ["a", {"y": ["b"]}], "z": "a"},
            {"x": ["c", {"d": ["d"]}], "z": "c"},
            {},
        ]
        new = [
            {"x": ["c", {"y": ["d"]}], "z": "c"},
            {},
        ]
        patch = jsonpatch.make_patch(old, new)
        result = jsonpatch.apply_patch(old, patch)
        self.assertEqual(result, new)

    def test_issue_138b(self):
        """Additionally tests escaping special characters."""
        old = {"/":
               [
                {"x": ["a", {"y": ["b"]}], "z": "a"},
                {"x": ["c", {"d": ["d"]}], "z": "c"},
                {},
                   ]
               }
        new = {"/":
               [
                {"x": ["c", {"y": ["d"]}], "z": "c"},
                {},
                   ]
               }
        patch = jsonpatch.make_patch(old, new)
        result = jsonpatch.apply_patch(old, patch)
        self.assertEqual(result, new)

        for operation in patch:
            self.assertTrue(operation['path'].startswith('/~1/'))
            self.assertTrue(operation.get('from', '/~1/').startswith('/~1/'))

    def test_issue_124(self):
        """Similar to issue 138, but for different operations."""
        old = ['a', 'b', ['d', 'e'], 'f']
        new = ['a', 'd', ['e', 'g']]
        patch = jsonpatch.make_patch(old, new)
        result = jsonpatch.apply_patch(old, patch)
        self.assertEqual(result, new)

    def assertMakesPatch(self, old, new):
        patch = jsonpatch.make_patch(old, new)
        self.assertEqual(jsonpatch.apply_patch(old, patch), new)
        for operation in patch:
            if operation['op'] == 'move':
                # RFC 6902, 4.4: 'from' must not be a proper prefix of 'path'
                self.assertFalse(
                    operation['path'].startswith(operation['from'] + '/'))

    def test_issue_179(self):
        """Moves must use locations that are valid after the operations
        between the removal and the addition of the moved value."""
        cases = [
            ({'d': {'arr': ['', 42, '', {'a': 1}]}},
             {'d': {'arr': [{'a': 1}, {'a': 1}, [1], {}, False, '',
                            {'a': 1}]}}),
            ({'d': {'arr': [42, -1, 42, True, {'b': 'x'}, [1], 42]}},
             {'d': {'arr': ['', None, False, {}, {}, 42]}}),
            ({'d': {'arr': [False, 42, [1], {'a': 1}, None, 42]}},
             {'d': {'arr': [None, 42, []]}}),
            # from an array into an object member
            ([0, {}], [1, {'a': 0}]),
            # operations on values inside the same array
            ([1, []], [[], [0], 1]),
            (['x', [1], 0], [0, [], 1]),
            ([0, {'a': 1}, 5], [1, {'a': 2}, 0]),
        ]
        for old, new in cases:
            with self.subTest(old=old, new=new):
                self.assertMakesPatch(old, new)

    def test_issue_212(self):
        """A changed object member named '-' is replaced, not rejected."""
        self.assertMakesPatch({'-': 0}, {'-': 1})
        self.assertMakesPatch({'a': {'-': [1]}}, {'a': {'-': [2]}})

    def test_move_with_numeric_object_keys(self):
        """Object keys that look like array indices are not shifted."""
        self.assertMakesPatch({'0': None, 'a': []}, {'1': [], 'a': [None]})
        self.assertMakesPatch({'0': None, 'a': []}, {'b': 1, 'a': [None]})

    def test_custom_types_diff(self):
        old = {'value': decimal.Decimal('1.0')}
        new = {'value': decimal.Decimal('1.00')}
        generated_patch = jsonpatch.JsonPatch.from_diff(
            old, new,  dumps=custom_types_dumps)
        str_patch = generated_patch.to_string(dumps=custom_types_dumps)
        loaded_patch = jsonpatch.JsonPatch.from_string(
            str_patch, loads=custom_types_loads)
        self.assertEqual(generated_patch, loaded_patch)
        new_from_patch = jsonpatch.apply_patch(old, generated_patch)
        self.assertEqual(new, new_from_patch)

    def test_custom_types_subclass(self):
        old = {'value': decimal.Decimal('1.0')}
        new = {'value': decimal.Decimal('1.00')}
        generated_patch = CustomTypesJsonPatch.from_diff(old, new)
        str_patch = generated_patch.to_string()
        loaded_patch = CustomTypesJsonPatch.from_string(str_patch)
        self.assertEqual(generated_patch, loaded_patch)
        new_from_patch = jsonpatch.apply_patch(old, loaded_patch)
        self.assertEqual(new, new_from_patch)

    def test_custom_types_subclass_load(self):
        old = {'value': decimal.Decimal('1.0')}
        new = {'value': decimal.Decimal('1.00')}
        patch = CustomTypesJsonPatch.from_string(
            '[{"op": "replace", "path": "/value", "value": {"__decimal__": "1.00"}}]')
        new_from_patch = jsonpatch.apply_patch(old, patch)
        self.assertEqual(new, new_from_patch)


class OptimizationTests(unittest.TestCase):
    def test_use_replace_instead_of_remove_add(self):
        src = {'foo': [1, 2, 3]}
        dst = {'foo': [3, 2, 3]}
        patch = list(jsonpatch.make_patch(src, dst))
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0]['op'], 'replace')
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_use_replace_instead_of_remove_add_nested(self):
        src = {'foo': [{'bar': 1, 'baz': 2}, {'bar': 2, 'baz': 3}]}
        dst = {'foo': [{'bar': 1}, {'bar': 2, 'baz': 3}]}
        patch = list(jsonpatch.make_patch(src, dst))

        exp = [{'op': 'remove', 'path': '/foo/0/baz'}]
        self.assertEqual(patch, exp)

        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_use_move_instead_of_remove_add(self):
        src = {'foo': [4, 1, 2, 3]}
        dst = {'foo': [1, 2, 3, 4]}
        patch = list(jsonpatch.make_patch(src, dst))
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0]['op'], 'move')
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_use_move_instead_of_add_remove(self):
        def fn(_src, _dst):
            patch = list(jsonpatch.make_patch(_src, _dst))
            # Check if there are only 'move' operations
            for p in patch:
                self.assertEqual(p['op'], 'move')
            res = jsonpatch.apply_patch(_src, patch)
            self.assertEqual(res, _dst)

        fn({'foo': [1, 2, 3]}, {'foo': [3, 1, 2]})
        fn([1, 2, 3], [3, 1, 2])
        fn({'foo': [1, 2, 3]}, {'foo': [3, 2, 1]})
        fn([1, 2, 3], [3, 2, 1])

    def test_use_move_regardless_of_member_order(self):
        src = {'a': {'x': 1, 'y': [True, {}]}}
        dst = {'b': {'y': [True, {}], 'x': 1}}
        patch = list(jsonpatch.make_patch(src, dst))
        self.assertEqual(patch, [{'op': 'move', 'from': '/a', 'path': '/b'}])

    def test_moves_change_indices_of_later_operations(self):
        src = [1, 2, 3, 4, 5]
        dst = [5, 4, 3, 2, 1]
        patch = jsonpatch.make_patch(src, dst)
        exp = [
            {'op': 'move', 'from': '/3', 'path': '/0'},
            {'op': 'move', 'from': '/2', 'path': '/3'},
            {'op': 'move', 'from': '/4', 'path': '/0'},
            {'op': 'move', 'from': '/2', 'path': '/4'},
        ]
        self.assertEqual(patch.patch, exp)
        self.assertEqual(patch.apply(src), dst)

    def test_moves_change_indices_in_nested_list(self):
        src = {'a': [5, {'b': [0, 1, 2]}, 6]}
        dst = {'a': [6, {'b': [0, 1, 3]}, 5]}
        patch = jsonpatch.make_patch(src, dst)
        exp = [
            {'op': 'replace', 'path': '/a/1/b/2', 'value': 3},
            {'op': 'move', 'from': '/a/2', 'path': '/a/0'},
            {'op': 'move', 'from': '/a/1', 'path': '/a/2'},
        ]
        self.assertEqual(patch.patch, exp)
        self.assertEqual(patch.apply(src), dst)

    def test_moves_in_long_list(self):
        """ This took seconds while each move found changed all operations
        after it one by one """
        src = list(range(2000))
        for dst, length in [(src[::-1], 1999),
                            (random.Random(2).sample(src, 2000), 1952)]:
            patch = jsonpatch.make_patch(src, dst)
            self.assertEqual(len(patch.patch), length)
            self.assertEqual({op['op'] for op in patch}, {'move'})
            self.assertEqual(patch.apply(src), dst)

    def test_moves_of_unhashable_values(self):
        src = {str(i): [i, {'a': i}] for i in range(2000)}
        dst = {str(i + 2000): [i, {'a': i}] for i in range(2000)}
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(len(patch.patch), 2000)
        self.assertEqual({op['op'] for op in patch}, {'move'})
        self.assertEqual(patch.apply(src), dst)

    def test_move_of_non_json_containers(self):
        """ UserDict and UserList get the same move key as the plain dict
        and list with the same members """
        src = [collections.UserDict({'x': 1}), 'B',
               collections.UserList([1, 2])]
        dst = ['B', collections.UserList([1, 2]),
               collections.UserDict({'x': 1})]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.patch,
                         [{'op': 'move', 'from': '/0', 'path': '/2'}])
        self.assertEqual(patch.to_string(),
                         '[{"op": "move", "from": "/0", "path": "/2"}]')
        self.assertEqual(patch.apply(src), dst)

    def test_dict_keys_are_copied_with_the_values(self):
        """ The patch keeps its own copy of the keys, and a key that is also
        a value stays the same object in it """
        class Key(str):
            pass
        key = Key('k')
        key.tag = ['original']
        src = {'a': 1}
        dst = {'a': 1, 'x': {key: key}}
        patch = jsonpatch.make_patch(src, dst)
        added = [op for op in patch.patch if op['op'] == 'add'][-1]['value']
        copied_key, = added
        self.assertIsNot(copied_key, key)
        self.assertIs(added[copied_key], copied_key)
        self.assertEqual(copied_key.tag, ['original'])
        copied_key.tag.append('changed')
        self.assertEqual(key.tag, ['original'])

    def test_success_if_replace_inside_dict(self):
        src = [{'a': 1, 'foo': {'b': 2, 'd': 5}}]
        dst = [{'a': 1, 'foo': {'b': 3, 'd': 6}}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.apply(src), dst)

    def test_success_if_replace_single_value(self):
        src = [{'a': 1, 'b': 2, 'd': 5}]
        dst = [{'a': 1, 'c': 3, 'd': 5}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.apply(src), dst)

    def test_success_if_replaced_by_object(self):
        src = [{'a': 1, 'b': 2, 'd': 5}]
        dst = [{'d': 6}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.apply(src), dst)

    def test_success_if_correct_patch_appied(self):
        src = [{'a': 1}, {'b': 2}]
        dst = [{'a': 1, 'b': 2}]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.apply(src), dst)

    def test_success_if_correct_expected_patch_appied(self):
        src = [{"a": 1, "b": 2}]
        dst = [{"b": 2, "c": 2}]
        exp = [
            {'path': '/0/a', 'op': 'remove'},
            {'path': '/0/c', 'op': 'add', 'value': 2}
        ]
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.patch, exp)
        # verify that this patch does what we expect
        res = jsonpatch.apply_patch(src, patch)
        self.assertEqual(res, dst)

    def test_minimal_patch(self):
        """ Test whether a minimal patch is created, see #36 """
        src = [{"foo": 1, "bar": 2}]
        dst = [{"foo": 2, "bar": 2}]

        patch = jsonpatch.make_patch(src, dst)

        exp = [
            {
                "path": "/0/foo",
                "value": 2,
                "op": "replace"
            }
        ]

        self.assertEqual(patch.patch, exp)

    def assertPatch(self, src, dst, exp):
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(patch.patch, exp)
        self.assertEqual(patch.apply(src), dst)

    def test_issue_78_insert_into_list_of_lists(self):
        """ Inserting an item adds it instead of changing the items that
        follow """
        self.assertPatch([[1, 'a']], [[2, 'b'], [1, 'a']],
                         [{'op': 'add', 'path': '/0', 'value': [2, 'b']}])

    def test_issue_78_insert_into_list_of_objects(self):
        src = [{'a': i} for i in [1, 3, 4, 5, 6, 7, 8, 9, 10]]
        dst = [{'a': i} for i in range(1, 11)]
        self.assertPatch(src, dst,
                         [{'op': 'add', 'path': '/1', 'value': {'a': 2}}])

    def test_issue_78_remove_from_list_of_objects(self):
        self.assertPatch([{'a': 1}, {'b': 2}], [{'b': 2}],
                         [{'op': 'remove', 'path': '/0'}])

    def test_issue_78_separate_changes(self):
        src = {'foo': [{'a': 1}, {'a': 3}, {'a': 5}, {'a': 6}, [7]]}
        dst = {'foo': [{'a': 1}, {'a': 2}, {'a': 3}, {'a': 5},
                       {'a': 6, 'b': 0}, [7]]}
        self.assertPatch(src, dst, [
            {'op': 'add', 'path': '/foo/1', 'value': {'a': 2}},
            {'op': 'add', 'path': '/foo/4/b', 'value': 0},
        ])
        self.assertPatch(dst, src, [
            {'op': 'remove', 'path': '/foo/1'},
            {'op': 'remove', 'path': '/foo/3/b'},
        ])

    def test_issue_78_items_equal_by_chance(self):
        """ Items are compared by position if matching up those that are
        equal takes more operations """
        self.assertPatch([1, 2, 3, 5], [1, 3, 3, 4], [
            {'op': 'replace', 'path': '/1', 'value': 3},
            {'op': 'replace', 'path': '/3', 'value': 4},
        ])

    def test_issue_78_items_paired_by_position(self):
        """ Objects are compared by position if matching up those that are
        equal pairs up objects that differ in more members """
        src = [{'x': 'A'}, {'x': 'X'}, {'b1': 'B1', 'b2': 'B2', 'b3': 'B3'}]
        dst = [{'x': 'X'}, {'x': 'X', 'c': 'C'},
               {'b1': 'D1', 'b2': 'B2', 'b3': 'B3'}]
        self.assertPatch(src, dst, [
            {'op': 'replace', 'path': '/0/x', 'value': 'X'},
            {'op': 'add', 'path': '/1/c', 'value': 'C'},
            {'op': 'replace', 'path': '/2/b1', 'value': 'D1'},
        ])

    def test_issue_78_object_member_order(self):
        """ Objects are matched up whatever the order of their members """
        self.assertPatch([{'a': 1, 'b': 2}], [{'x': 0}, {'b': 2, 'a': 1}],
                         [{'op': 'add', 'path': '/0', 'value': {'x': 0}}])

    def test_issue_78_frequent_items(self):
        """ Items that occur often in long lists are matched up, too """
        self.assertPatch([0] * 300, [1] + [0] * 300 + [2], [
            {'op': 'add', 'path': '/0', 'value': 1},
            {'op': 'add', 'path': '/301', 'value': 2},
        ])
        self.assertPatch(
            [{} for _ in range(300)],
            [{'a': 1}] + [{} for _ in range(300)] + [{'b': 2}], [
                {'op': 'add', 'path': '/0', 'value': {'a': 1}},
                {'op': 'add', 'path': '/301', 'value': {'b': 2}},
            ])

    def test_issue_78_items_not_serializable(self):
        """ Items that cannot be serialized with sorted object members are
        compared by position """
        src = [{1: 'a', 'b': 0}, {1: 'a'}]
        dst = [{1: 'a', 'b': 1}, {1: 'a'}]
        self.assertEqual(jsonpatch.make_patch(src, dst).patch,
                         [{'op': 'replace', 'path': '/0/b', 'value': 1}])

    def test_long_list_of_repeated_items_is_compared_by_position(self):
        """ Matching up would compare each item with about 133 equal items,
        while only two items differ by position """
        src = [i % 150 for i in range(20000)]
        dst = [-1] + src[1:-1] + [-2]
        with mock.patch('jsonpatch.SequenceMatcher',
                        side_effect=AssertionError('matched up')):
            patch = jsonpatch.make_patch(src, dst)
        self.assertEqual(len(patch.patch), 2)
        self.assertEqual(patch.apply(src), dst)

    def test_long_list_of_repeated_items_is_matched_up(self):
        """ Comparing by position would change the items between the changes,
        as they are shifted """
        rng = random.Random(0)
        src = [rng.randrange(150) for _ in range(9000)]
        dst = src[:1000] + [-1] + src[1000:5000] + src[5001:8000] + [-2] + \
            src[8000:]
        self.assertPatch(src, dst, [
            {'op': 'add', 'path': '/1000', 'value': -1},
            {'op': 'remove', 'path': '/5001'},
            {'op': 'add', 'path': '/8000', 'value': -2},
        ])


class GenerateTestOpsTests(unittest.TestCase):
    """ make_patch(..., generate_test_ops=True) tests the values it removes
    or replaces """

    def make_patch(self, src, dst, **kwargs):
        patch = jsonpatch.make_patch(src, dst, generate_test_ops=True, **kwargs)
        self.assertEqual(patch.apply(src), dst)
        return patch.patch

    def test_disabled_by_default(self):
        patch = jsonpatch.make_patch({'a': 1, 'b': 2}, {'a': 3})
        self.assertNotIn('test', [op['op'] for op in patch])

    def test_replace(self):
        self.assertEqual(self.make_patch({'x/y': 1}, {'x/y': 2}), [
            {'op': 'test', 'path': '/x~1y', 'value': 1},
            {'op': 'replace', 'path': '/x~1y', 'value': 2},
        ])

    def test_replace_root(self):
        self.assertEqual(self.make_patch(1, [1]), [
            {'op': 'test', 'path': '', 'value': 1},
            {'op': 'replace', 'path': '', 'value': [1]},
        ])

    def test_remove(self):
        src = {'name': 'fred', 'friend': 'barney', 'spouse': 'wilma'}
        dst = {'name': 'fred', 'spouse': 'wilma'}
        self.assertEqual(self.make_patch(src, dst), [
            {'op': 'test', 'path': '/friend', 'value': 'barney'},
            {'op': 'remove', 'path': '/friend'},
        ])

    def test_replaced_array_item(self):
        # a remove and an add of the same array item are merged to a replace
        self.assertEqual(self.make_patch({'foo': [1, 2, 3]}, {'foo': [3, 2, 3]}), [
            {'op': 'test', 'path': '/foo/0', 'value': 1},
            {'op': 'replace', 'path': '/foo/0', 'value': 3},
        ])

    def test_array_indices_of_tests(self):
        # each test is at the index the item has when it is removed
        self.assertEqual(self.make_patch([1, 2, 3, 4], [2, 4]), [
            {'op': 'test', 'path': '/0', 'value': 1},
            {'op': 'remove', 'path': '/0'},
            {'op': 'test', 'path': '/1', 'value': 3},
            {'op': 'remove', 'path': '/1'},
        ])

    def test_moves_are_not_tested(self):
        # the removed value is moved instead, so it is not tested
        self.assertEqual(self.make_patch({'a': {'x': 1}}, {'b': {'x': 1}}),
                         [{'op': 'move', 'from': '/a', 'path': '/b'}])
        self.assertEqual(self.make_patch([4, 1, 2, 3], [1, 2, 3, 4]),
                         [{'op': 'move', 'from': '/0', 'path': '/3'}])

    def test_without_move_optimization(self):
        patch = jsonpatch.JsonPatch.from_diff(
            {'a': {'x': 1}}, {'b': {'x': 1}}, optimization=False,
            generate_test_ops=True)
        self.assertEqual(patch.patch, [
            {'op': 'test', 'path': '/a', 'value': {'x': 1}},
            {'op': 'remove', 'path': '/a'},
            {'op': 'add', 'path': '/b', 'value': {'x': 1}},
        ])

    def test_same_operations_besides_tests(self):
        documents = [
            ({'foo': 'bar', 'numbers': [1, 3, 4, 8]},
             {'baz': 'qux', 'numbers': [1, 4, 7]}),
            ([8, 7, 2, 1, 0, 9, 4, 3, 5, 6], [7, 2, 1, 0, 9, 4, 3, 6, 5, 8]),
            ({'school': {'names': ['Kevin', 'Carl']}},
             {'school': {'names': ['Carl', 'Kate', 'Kevin', 'Jake']}}),
            ({'A': {'D': 1.0}, 'B': {'E': 'a'}},
             {'A': {'C': 'a'}, 'B': {'C': True}}),
            ([{'a': 1, 'b': 2, 'd': 5}], [{'d': 6}]),
        ]
        for src, dst in documents:
            with self.subTest(src=src, dst=dst):
                plain = jsonpatch.make_patch(src, dst).patch
                tested = self.make_patch(src, dst)
                self.assertEqual([op for op in tested if op['op'] != 'test'],
                                 plain)
                for i, op in enumerate(tested):
                    if op['op'] == 'test':
                        self.assertIn(tested[i + 1]['op'],
                                      ('remove', 'replace'))
                        self.assertEqual(tested[i + 1]['path'], op['path'])
                self.assertEqual(
                    sum(op['op'] == 'test' for op in tested),
                    sum(op['op'] in ('remove', 'replace') for op in plain))

    def test_nan_values(self):
        # NaN is not equal to itself under Python ==, but make_patch treats two
        # NaNs as equal (via json.dumps). test must agree, or generate_test_ops
        # patches that touch a NaN field fail when applied.
        nan = float('nan')
        for src, dst in (
            ({'a': nan}, {'a': 1}),
            ({'a': [nan, 2]}, {'a': [3, 2]}),
            ({'a': {'b': nan}}, {'a': {'b': 0.0}}),
        ):
            with self.subTest(src=src, dst=dst):
                self.make_patch(src, dst)
        self.assertEqual(jsonpatch.make_patch({'a': nan}, {'a': nan}).patch, [])
        jsonpatch.apply_patch(
            {'a': nan}, [{'op': 'test', 'path': '/a', 'value': nan}])
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            jsonpatch.apply_patch(
                {'a': nan}, [{'op': 'test', 'path': '/a', 'value': 0.0}])

    def test_fails_on_changed_values(self):
        patch = jsonpatch.make_patch({'a': 1, 'b': [1, 2]}, {'b': [1]},
                                     generate_test_ops=True)
        for doc in ({'a': 2, 'b': [1, 2]}, {'a': 1, 'b': [1, 3]}):
            with self.subTest(doc=doc):
                with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                    patch.apply(doc)

    def test_tested_values_are_copies(self):
        # changing src after diffing does not change what is tested
        src = {'a': {'nested': [1]}, 'b': [1]}
        original = copy.deepcopy(src)
        patch = jsonpatch.make_patch(src, {'b': 2}, generate_test_ops=True)
        src['a']['nested'].append(2)
        src['b'].append(2)
        self.assertEqual(patch.patch, [
            {'op': 'test', 'path': '/a', 'value': {'nested': [1]}},
            {'op': 'remove', 'path': '/a'},
            {'op': 'test', 'path': '/b', 'value': [1]},
            {'op': 'replace', 'path': '/b', 'value': 2},
        ])
        self.assertEqual(patch.apply(original), {'b': 2})
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            patch.apply(src)

    def test_from_diff(self):
        patch = jsonpatch.JsonPatch.from_diff({'a': 1}, {},
                                              generate_test_ops=True)
        self.assertEqual(patch.patch, [{'op': 'test', 'path': '/a', 'value': 1},
                                       {'op': 'remove', 'path': '/a'}])


class ArrayItemsTests(unittest.TestCase):
    """ The labels that order the items of an array in make_patch run out
    between two items, and have to be spread out again. make_patch gets there
    after about 2 ** 16 insertions, e.g. for ['a', 'b'] and
    list(range(2 ** 16 + 20)), but inserting at the same index halves the
    space between the labels each time """

    def test_insert_at_same_index(self):
        items = jsonpatch._ArrayItems()
        first, last = items.at(0), items.at(1)
        with mock.patch.object(jsonpatch._ArrayItems, '_relabel', autospec=True,
                               side_effect=jsonpatch._ArrayItems._relabel) as relabel:
            inserted = [items.insert(1) for _ in range(40)]
        relabel.assert_called()

        # each item is inserted directly after the first, in front of the
        # ones inserted before it
        expected = [first] + inserted[::-1] + [last]
        self.assertEqual(items.present, expected)
        self.assertEqual(items.labels, [item.label for item in expected])
        self.assertEqual(items.labels, sorted(set(items.labels)))
        self.assertEqual([item.index() for item in expected], list(range(42)))

        # removed items keep the index they would have in the array
        items.remove(inserted[0])
        items.remove(first)
        self.assertEqual(items.present, inserted[:0:-1] + [last])
        self.assertEqual(inserted[0].index(), 39)
        self.assertEqual(first.index(), 0)

        items.reset()
        self.assertEqual(items.present, [first, last])


class ListTests(unittest.TestCase):

    def test_fail_prone_list_1(self):
        """ Test making and applying a patch of the root is a list """
        src = ['a', 'r', 'b']
        dst = ['b', 'o']
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_fail_prone_list_2(self):
        """ Test making and applying a patch of the root is a list """
        src = ['a', 'r', 'b', 'x', 'm', 'n']
        dst = ['b', 'o', 'm', 'n']
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_fail_prone_list_3(self):
        """ Test making and applying a patch of the root is a list """
        src = ['boo1', 'bar', 'foo1', 'qux']
        dst = ['qux', 'bar']
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)

    def test_fail_prone_list_4(self):
        """ Test making and applying a patch of the root is a list """
        src = ['bar1', 59, 'foo1', 'foo']
        dst = ['foo', 'bar', 'foo1']
        patch = jsonpatch.make_patch(src, dst)
        res = patch.apply(src)
        self.assertEqual(res, dst)


class InvalidInputTests(unittest.TestCase):

    def test_missing_op(self):
        # an "op" member is required
        src = {"foo": "bar"}
        patch_obj = [{"path": "/child", "value": {"grandchild": {}}}]
        self.assertRaises(jsonpatch.JsonPatchException, jsonpatch.apply_patch, src, patch_obj)

    def test_invalid_op(self):
        # "invalid" is not a valid operation
        src = {"foo": "bar"}
        patch_obj = [{"op": "invalid", "path": "/child", "value": {"grandchild": {}}}]
        self.assertRaises(jsonpatch.JsonPatchException, jsonpatch.apply_patch, src, patch_obj)

    def test_operation_not_an_object(self):
        # each element of a patch has to be an object, #215
        src = {"foo": "bar"}
        for operation in [0, None, True, [], ["op", "add"]]:
            self.assertRaises(jsonpatch.InvalidJsonPatch, jsonpatch.apply_patch, src, [operation])

    def test_invalid_from(self):
        # "from" has to be a JSON pointer, like "path", #215
        src = {"foo": "bar"}
        for op in ("move", "copy"):
            for from_ in [0, None, ["foo"], {"foo": "bar"}]:
                patch_obj = [{"op": op, "from": from_, "path": "/baz"}]
                self.assertRaises(jsonpatch.InvalidJsonPatch, jsonpatch.apply_patch, src, patch_obj)

    def test_duplicate_members_in_string_patch(self):
        # an operation with two "op" (or "path") members is invalid, though
        # json.loads would silently keep the last one
        src = {"foo": "bar"}
        for patch_str in [
            '[{"op": "add", "path": "/baz", "value": "qux", "op": "move", "from": "/foo"}]',
            '[{"op": "add", "path": "/baz", "path": "/qux", "value": 1}]',
        ]:
            self.assertRaises(jsonpatch.InvalidJsonPatch, jsonpatch.apply_patch, src, patch_str)
            self.assertRaises(jsonpatch.InvalidJsonPatch, jsonpatch.JsonPatch.from_string, patch_str)


class ConflictTests(unittest.TestCase):

    def test_remove_indexerror(self):
        src = {"foo": [1, 2]}
        patch_obj = [{"op": "remove", "path": "/foo/10"}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_remove_keyerror(self):
        src = {"foo": [1, 2]}
        patch_obj = [{"op": "remove", "path": "/foo/b"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, src, patch_obj)

    def test_remove_keyerror_dict(self):
        src = {'foo': {'bar': 'barz'}}
        patch_obj = [{"op": "remove", "path": "/foo/non-existent"}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_remove_from_immutable_sequence(self):
        for src, path in [((1, 2), '/0'), ({'foo': (1, 2)}, '/foo/0')]:
            for in_place in (False, True):
                with self.subTest(src=src, in_place=in_place):
                    original = copy.deepcopy(src)
                    patch_obj = [{'op': 'remove', 'path': path}]
                    with self.assertRaises(jsonpatch.JsonPatchConflict):
                        jsonpatch.apply_patch(src, patch_obj, in_place=in_place)
                    self.assertEqual(src, original)

    def test_remove_from_read_only_mapping(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                data = {'foo': 1}
                src = MappingProxyType(data)
                path = '/foo'
                if nested:
                    src = {'bar': src}
                    path = '/bar/foo'
                patch_obj = [{'op': 'remove', 'path': path}]
                with self.assertRaises(jsonpatch.JsonPatchConflict):
                    jsonpatch.apply_patch(src, patch_obj, in_place=True)
                self.assertEqual(data, {'foo': 1})

    def test_move_from_immutable_sequence(self):
        for in_place in (False, True):
            with self.subTest(in_place=in_place):
                src = {'foo': (1, 2), 'bar': []}
                patch_obj = [{'op': 'move', 'from': '/foo/0', 'path': '/bar/-'}]
                with self.assertRaises(jsonpatch.JsonPatchConflict):
                    jsonpatch.apply_patch(src, patch_obj, in_place=in_place)
                self.assertEqual(src, {'foo': (1, 2), 'bar': []})

    def test_failed_move_in_place_keeps_value(self):
        conflict = jsonpatch.JsonPatchConflict
        not_found = jsonpointer.JsonPointerException
        full = collections.deque([1], maxlen=1)
        cases = [
            # the array is one item shorter once the value is removed
            ({'l': [1, 2, 3]}, '/l/0', '/l/3', conflict),
            ({'l': [1, 2, 3]}, '/l/1', '/missing/0', not_found),
            ({'a': [1]}, '/a', '/missing/a', not_found),
            ({'o': {'a': 1}, 'l': []}, '/o/a', '/l/1', conflict),
            ({'d': collections.deque([2, 3]), 'full': full},
             '/d/0', '/full/0', IndexError),
        ]
        for doc, from_, path, exc in cases:
            for atomic in (False, True):
                with self.subTest(doc=doc, path=path, atomic=atomic):
                    res = copy.deepcopy(doc)
                    patch = [{'op': 'move', 'from': from_, 'path': path}]
                    with self.assertRaises(exc):
                        jsonpatch.apply_patch(res, patch, in_place=True,
                                              atomic=atomic)
                    self.assertEqual(res, doc)

    def test_failed_move_in_place_keeps_value_once(self):
        class NotifyingDict(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                raise self.error

        class NotifyingList(list):
            def insert(self, index, value):
                super().insert(index, value)
                raise self.error

            def append(self, value):
                super().append(value)
                raise self.error

        class NotifyingDeque(collections.deque):
            def insert(self, index, value):
                if len(self) == self.maxlen:
                    self.pop()
                super().insert(index, value)
                raise self.error

        def notifying_instance():
            class Deque(collections.deque):
                pass

            def insert(index, value):
                Deque.insert(target, index, value)
                raise target.error

            target = Deque()
            target.insert = insert
            return target

        # the target has the value already, so it must not be put back
        cases = [
            (NotifyingDict, '/t/b', {'b': 1}),
            (NotifyingList, '/t/0', [1]),
            (NotifyingList, '/t/-', [1]),
            (lambda: NotifyingDeque([0], 1), '/t/0', collections.deque([1])),
            (notifying_instance, '/t/0', collections.deque([1])),
        ]
        errors = [
            RuntimeError('callback failed'),
            IndexError('callback failed'),
            jsonpatch.JsonPatchConflict('callback failed'),
            jsonpointer.JsonPointerException('callback failed'),
        ]
        for make, path, expected in cases:
            for error in errors:
                with self.subTest(path=path, error=type(error).__name__):
                    target = make()
                    target.error = error
                    doc = {'a': 1, 't': target}
                    patch = [{'op': 'move', 'from': '/a', 'path': path}]
                    with self.assertRaises(type(error)):
                        jsonpatch.apply_patch(doc, patch, in_place=True)
                    self.assertEqual(doc, {'t': expected})

    def test_move_to_proxy(self):
        # the type of the proxy has no insert method, only the proxy has
        target = collections.UserList([2])
        patch = [{'op': 'move', 'from': '/a', 'path': '/l/0'}]
        jsonpatch.apply_patch({'a': 1, 'l': weakref.proxy(target)}, patch,
                              in_place=True)
        self.assertEqual(target, [1, 2])

    def test_failed_move_from_duck_typed_mapping(self):
        class ItemStore:
            def __init__(self):
                self.data = {'a': 1}

            def __getitem__(self, key):
                return self.data[key]

            def __delitem__(self, key):
                del self.data[key]

        # it can't take the value back; the error is still that of the move
        patch = [{'op': 'move', 'from': '/s/a', 'path': '/l/1'}]
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.apply_patch({'s': ItemStore(), 'l': []}, patch,
                                  in_place=True)

    def test_remove_from_duck_typed_mapping(self):
        class IndexedObject:
            def __init__(self):
                self.data = {'foo': 1, 'bar': 2}

            def __getitem__(self, key):
                return self.data[key]

            def __delitem__(self, key):
                del self.data[key]

        src = IndexedObject()
        patch_obj = [{'op': 'remove', 'path': '/foo'}]
        result = jsonpatch.apply_patch(src, patch_obj, in_place=True)
        self.assertIs(result, src)
        self.assertEqual(src.data, {'bar': 2})

    def test_insert_oob(self):
        src = {"foo": [1, 2]}
        patch_obj = [{"op": "add", "path": "/foo/10", "value": 1}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_move_into_child(self):
        src = {"foo": {"bar": {"baz": 1}}}
        patch_obj = [{"op": "move", "from": "/foo", "path": "/foo/bar"}]
        self.assertRaises(jsonpatch.JsonPatchException, jsonpatch.apply_patch, src, patch_obj)

    def test_move_whole_document_into_own_child(self):
        for src, path in [([], '/-'), ([1], '/0'), ({}, '/a'), ({'a': {}}, '/a/b')]:
            patch_obj = [{"op": "move", "from": "", "path": path}]
            self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_move_whole_document_onto_itself(self):
        for src in [[1], {'a': 1}]:
            res = jsonpatch.apply_patch(src, [{"op": "move", "from": "", "path": ""}])
            self.assertEqual(res, src)

    def test_move_onto_itself_must_exist(self):
        src = {'foo': [1]}
        for path in ['/bar', '/foo/1']:
            patch_obj = [{"op": "move", "from": path, "path": path}]
            self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_replace_oob(self):
        src = {"foo": [1, 2]}
        patch_obj = [{"op": "replace", "path": "/foo/10", "value": 10}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_replace_oob_length(self):
        src = {"foo": [0, 1]}
        patch_obj = [{"op": "replace", "path": "/foo/2", "value": 2}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_replace_missing(self):
        src = {"foo": 1}
        patch_obj = [{"op": "replace", "path": "/bar", "value": 10}]
        self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)

    def test_add_replace_in_immutable_sequence(self):
        # a tuple can be indexed like an array, but not be modified
        src = {"foo": (1, 2)}
        for patch_obj in [
            [{"op": "add", "path": "/foo/0", "value": 0}],
            [{"op": "add", "path": "/foo/-", "value": 3}],
            [{"op": "replace", "path": "/foo/0", "value": 0}],
        ]:
            self.assertRaises(jsonpatch.JsonPatchConflict, jsonpatch.apply_patch, src, patch_obj)


class StringIndexingTests(unittest.TestCase):
    """ RFC 6901 pointers must not index into strings (#178) """

    def setUp(self):
        self.src = {"foo": "should-not-be-indexable"}

    def test_test(self):
        patch_obj = [{"op": "test", "path": "/foo/0", "value": "s"}]
        self.assertRaises(jsonpatch.JsonPatchTestFailed, jsonpatch.apply_patch, self.src, patch_obj)

    def test_test_nested(self):
        patch_obj = [{"op": "test", "path": "/foo/0/0", "value": "s"}]
        self.assertRaises(jsonpatch.JsonPatchTestFailed, jsonpatch.apply_patch, self.src, patch_obj)

    def test_copy(self):
        patch_obj = [{"op": "copy", "from": "/foo/0", "path": "/bar"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, self.src, patch_obj)

    def test_move(self):
        patch_obj = [{"op": "move", "from": "/foo/0", "path": "/bar"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, self.src, patch_obj)

    def test_remove(self):
        patch_obj = [{"op": "remove", "path": "/foo/0"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, self.src, patch_obj)

    def test_add(self):
        patch_obj = [{"op": "add", "path": "/foo/0", "value": "x"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, self.src, patch_obj)

    def test_replace(self):
        patch_obj = [{"op": "replace", "path": "/foo/0", "value": "x"}]
        self.assertRaises(jsonpointer.JsonPointerException, jsonpatch.apply_patch, self.src, patch_obj)

    def test_root_string(self):
        patch_obj = [{"op": "test", "path": "/0", "value": "a"}]
        self.assertRaises(jsonpatch.JsonPatchTestFailed, jsonpatch.apply_patch, "abc", patch_obj)

    def test_whole_string_value(self):
        patch_obj = [
            {"op": "test", "path": "/foo", "value": "should-not-be-indexable"},
            {"op": "copy", "from": "/foo", "path": "/bar"},
        ]
        res = jsonpatch.apply_patch(self.src, patch_obj)
        self.assertEqual(res, {"foo": "should-not-be-indexable",
                               "bar": "should-not-be-indexable"})

    def test_root_string_whole_document(self):
        patch_obj = [{"op": "test", "path": "", "value": "abc"}]
        self.assertEqual(jsonpatch.apply_patch("abc", patch_obj), "abc")


class JsonPointerTests(unittest.TestCase):

    def test_create_with_pointer(self):

        patch = jsonpatch.JsonPatch([
            {'op': 'add', 'path': jsonpointer.JsonPointer('/foo'), 'value': 'bar'},
            {'op': 'add', 'path': jsonpointer.JsonPointer('/baz'), 'value': [1, 2, 3]},
            {'op': 'remove', 'path': jsonpointer.JsonPointer('/baz/1')},
            {'op': 'test', 'path': jsonpointer.JsonPointer('/baz'), 'value': [1, 3]},
            {'op': 'replace', 'path': jsonpointer.JsonPointer('/baz/0'), 'value': 42},
            {'op': 'remove', 'path': jsonpointer.JsonPointer('/baz/1')},
            {'op': 'move', 'from': jsonpointer.JsonPointer('/foo'), 'path': jsonpointer.JsonPointer('/bar')},

        ])
        doc = {}
        result = patch.apply(doc)
        expected = {'bar': 'bar', 'baz': [42]}
        self.assertEqual(result, expected)

    def test_copy_from_pointer(self):
        patch = jsonpatch.JsonPatch([
            {'op': 'copy', 'from': jsonpointer.JsonPointer('/foo'), 'path': '/bar'},
        ])
        self.assertEqual(patch.apply({'foo': 1}), {'foo': 1, 'bar': 1})

    def pointer_and_string_operations(self, pointer_cls=jsonpointer.JsonPointer,
                                      paths=('/foo', '/bar/0', '')):
        foo, bar, root = paths
        with_strings = [
            {'op': 'add', 'path': foo, 'value': [1]},
            {'op': 'move', 'from': foo, 'path': bar},
            {'op': 'copy', 'from': root, 'path': foo},
            {'op': 'copy', 'from': foo, 'path': bar},
        ]
        with_pointers = [
            {'op': 'add', 'path': pointer_cls(foo), 'value': [1]},
            {'op': 'move', 'from': pointer_cls(foo), 'path': pointer_cls(bar)},
            {'op': 'copy', 'from': pointer_cls(root), 'path': foo},
            {'op': 'copy', 'from': foo, 'path': pointer_cls(bar)},
        ]
        return with_pointers, with_strings

    def test_patch_with_pointers_is_serializable(self):
        with_pointers, with_strings = self.pointer_and_string_operations()
        patch = jsonpatch.JsonPatch(with_pointers)
        self.assertEqual(patch.patch, with_strings)
        self.assertEqual(list(patch), with_strings)
        self.assertEqual(json.loads(patch.to_string()), with_strings)
        self.assertEqual(json.loads(str(patch)), with_strings)
        self.assertEqual(jsonpatch.JsonPatch.from_string(patch.to_string()), patch)

    def test_patch_with_pointers_equals_patch_with_strings(self):
        with_pointers, with_strings = self.pointer_and_string_operations()
        patch = jsonpatch.JsonPatch(with_pointers)
        other = jsonpatch.JsonPatch(with_strings)
        self.assertEqual(patch, other)
        self.assertEqual(hash(patch), hash(other))
        self.assertEqual(len({patch, other}), 1)
        doc = {'bar': []}
        self.assertEqual(patch.apply(doc), other.apply(doc))

    def test_patch_with_pointers_does_not_change_the_operations(self):
        with_pointers, _ = self.pointer_and_string_operations()
        pointers = [(op, member, op[member]) for op in with_pointers
                    for member in ('path', 'from')
                    if isinstance(op.get(member), jsonpointer.JsonPointer)]
        jsonpatch.JsonPatch(with_pointers).apply({'bar': []})
        self.assertEqual(len(pointers), 5)
        for op, member, pointer in pointers:
            self.assertIs(op[member], pointer)

    def test_patch_with_pointers_as_read_only_mappings(self):
        with_pointers, with_strings = self.pointer_and_string_operations()
        patch = jsonpatch.JsonPatch(map(MappingProxyType, with_pointers))
        self.assertEqual(patch.patch, with_strings)
        self.assertTrue(all(type(op) is dict for op in patch))

    def test_patch_with_pointers_of_custom_class(self):
        with_pointers, with_strings = self.pointer_and_string_operations(
            DotJsonPointer, ('foo', 'bar.0', ''))
        patch = jsonpatch.JsonPatch(with_pointers, pointer_cls=DotJsonPointer)
        other = jsonpatch.JsonPatch(with_strings, pointer_cls=DotJsonPointer)
        self.assertEqual(patch.patch, with_strings)
        self.assertEqual(patch, other)
        self.assertEqual(patch.apply({'bar': []}), other.apply({'bar': []}))

    def test_operation_with_pointers_equals_operation_with_strings(self):
        with_pointers, with_strings = self.pointer_and_string_operations()
        for pointers, strings in zip(with_pointers, with_strings):
            with self.subTest(operation=strings):
                cls = jsonpatch.JsonPatch.operations[strings['op']]
                operation, other = cls(pointers), cls(strings)
                self.assertEqual(operation, other)
                self.assertEqual(other, operation)
                self.assertEqual(hash(operation), hash(other))
                self.assertEqual(operation.location, other.location)
                # setters change the operation it was created from, so it
                # is not replaced by a copy without pointers
                self.assertIs(operation.operation, pointers)
        self.assertNotEqual(
            jsonpatch.RemoveOperation({'op': 'remove', 'path': jsonpointer.JsonPointer('/a')}),
            jsonpatch.RemoveOperation({'op': 'remove', 'path': '/b'}))

    def test_operation_setters_with_pointers(self):
        pointers = {'op': 'move', 'from': jsonpointer.JsonPointer('/a/b'),
                    'path': jsonpointer.JsonPointer('/c/d')}
        operation = jsonpatch.MoveOperation(pointers)
        operation.key = 'e'
        operation.from_key = 'f'
        self.assertEqual(pointers,
                         {'op': 'move', 'from': '/a/f', 'path': '/c/e'})
        self.assertEqual(operation.apply({'a': {'f': 1}, 'c': {}}),
                         {'a': {}, 'c': {'e': 1}})


class JsonPatchCreationTest(unittest.TestCase):

    def test_creation_rejects_non_sequence_documents(self):
        for patch in ({}, {'op': 'add', 'path': '/a', 'value': 1},
                      MappingProxyType({}), '', b'', None, True, False,
                      0, 1, 1.5):
            with self.subTest(patch=patch):
                with self.assertRaises(jsonpatch.InvalidJsonPatch):
                    jsonpatch.JsonPatch(patch)

    def test_serialized_patch_rejects_non_array_documents(self):
        for patch in ({}, {'op': 'add', 'path': '/a', 'value': 1},
                      '', 'text', None, True, False, 0, 1, 1.5):
            for serialized in (json.dumps(patch), json.dumps(patch).encode()):
                with self.subTest(patch=serialized):
                    with self.assertRaises(jsonpatch.InvalidJsonPatch):
                        jsonpatch.JsonPatch.from_string(serialized)
                    doc = {'a': 'unchanged'}
                    with self.assertRaises(jsonpatch.InvalidJsonPatch):
                        jsonpatch.apply_patch(doc, serialized, in_place=True)
                    self.assertEqual(doc, {'a': 'unchanged'})

    def test_creation_preserves_operation_sequences(self):
        for operations in ([], (),
                           [{'op': 'add', 'path': '/a', 'value': 1}],
                           ({'op': 'add', 'path': '/a', 'value': 1},)):
            with self.subTest(operations=operations):
                patch = jsonpatch.JsonPatch(operations)
                self.assertIsInstance(patch.patch, list)
                self.assertEqual(patch.patch, list(operations))
                self.assertEqual(patch.apply({}), {'a': 1} if operations else {})

    def test_creation_normalizes_abstract_operations(self):
        operation = MappingProxyType({'op': 'add', 'path': '/a', 'value': 1})
        for operations in ([operation], (operation,), iter([operation])):
            with self.subTest(operations=type(operations).__name__):
                patch = jsonpatch.JsonPatch(operations)
                self.assertIsInstance(patch.patch, list)
                self.assertIsInstance(patch.patch[0], dict)
                self.assertIsInstance(next(iter(patch)), dict)
                self.assertEqual(json.loads(patch.to_string()), [dict(operation)])
                patch.patch[0]['path'] = '/b'
                self.assertEqual(patch.apply({}), {'b': 1})
                self.assertEqual(operation['path'], '/a')

    def test_operation_normalizes_read_only_mapping(self):
        operation = MappingProxyType({
            'op': 'move', 'from': '/a/0', 'path': '/b/0'})
        move = jsonpatch.MoveOperation(operation)
        self.assertIsInstance(move.operation, dict)
        move.key = 1
        move.from_key = 2
        self.assertEqual(move.operation['path'], '/b/1')
        self.assertEqual(move.operation['from'], '/a/2')
        self.assertEqual(operation['path'], '/b/0')
        self.assertEqual(operation['from'], '/a/0')

    def test_creation_fails_with_invalid_patch(self):
        invalid_patches = [
            {'path': '/foo', 'value': 'bar'},
            {'op': 0xADD, 'path': '/foo', 'value': 'bar'},
            {'op': 'boo', 'path': '/foo', 'value': 'bar'},
            {'op': 'add',                 'value': 'bar'},
        ]
        for patch in invalid_patches:
            with self.assertRaises(jsonpatch.InvalidJsonPatch):
                jsonpatch.JsonPatch([patch])

        with self.assertRaises(jsonpointer.JsonPointerException):
            jsonpatch.JsonPatch([{'op': 'add', 'path': 'foo', 'value': 'bar'}])


class UtilityMethodTests(unittest.TestCase):

    def test_boolean_coercion(self):
        empty_patch = jsonpatch.JsonPatch([])
        self.assertFalse(empty_patch)

    def test_patch_equality(self):
        p = jsonpatch.JsonPatch([{'op': 'add', 'path': '/foo', 'value': 'bar'}])
        q = jsonpatch.JsonPatch([{'op': 'add', 'path': '/foo', 'value': 'bar'}])
        different_op = jsonpatch.JsonPatch([{'op': 'remove', 'path': '/foo'}])
        different_path = jsonpatch.JsonPatch([{'op': 'add', 'path': '/bar', 'value': 'bar'}])
        different_value = jsonpatch.JsonPatch([{'op': 'add', 'path': '/foo', 'value': 'foo'}])
        self.assertNotEqual(p, different_op)
        self.assertNotEqual(p, different_path)
        self.assertNotEqual(p, different_value)
        self.assertEqual(p, q)

    def test_operation_equality(self):
        add = jsonpatch.AddOperation({'path': '/new-element', 'value': 'new-value'})
        add2 = jsonpatch.AddOperation({'path': '/new-element', 'value': 'new-value'})
        rm = jsonpatch.RemoveOperation({'path': '/target'})
        self.assertEqual(add, add2)
        self.assertNotEqual(add, rm)

    def test_add_operation_structure(self):
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.AddOperation({'path': '/'}).apply({})

    def test_replace_operation_structure(self):
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.ReplaceOperation({'path': '/'}).apply({})

        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.ReplaceOperation({'path': '/top/-', 'value': 'foo'}).apply({'top': ['value']})

        # for an object, '-' is an ordinary member name (#212)
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.ReplaceOperation({'path': '/top/-', 'value': 'foo'}).apply({'top': {'inner': 'value'}})

        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.ReplaceOperation({'path': '/top/missing', 'value': 'foo'}).apply({'top': {'inner': 'value'}})

    def test_move_operation_structure(self):
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.MoveOperation({'path': '/target'}).apply({})

        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.MoveOperation({'from': '/source', 'path': '/target'}).apply({})

    def test_test_operation_structure(self):
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            jsonpatch.TestOperation({'path': '/target'}).apply({})

        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.TestOperation({'path': '/target'}).apply({'target': 'value'})

    def test_copy_operation_structure(self):
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.CopyOperation({'path': '/target'}).apply({})

        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.CopyOperation({'path': '/target', 'from': '/source'}).apply({})

        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.CopyOperation({'path': '/target', 'from': '/source'}).apply({})


class OperationLocationTests(unittest.TestCase):
    """ The parts of 'path' and 'from' that operations expose, also to change
    them in place """

    def test_path_and_key(self):
        op = jsonpatch.RemoveOperation({'op': 'remove', 'path': '/a/0/b'})
        # unlike the 'path' member, path is only the parts before the key
        self.assertEqual(op.path, '/a/0')
        self.assertEqual(op.key, 'b')
        # array indices are ints, other parts stay strings
        self.assertEqual([op.get_part(i) for i in range(3)], ['a', 0, 'b'])
        self.assertEqual(op.get_part(-2), 0)

        op = jsonpatch.AddOperation({'op': 'add', 'path': '/foo/-', 'value': 1})
        self.assertEqual((op.path, op.key), ('/foo', '-'))
        op = jsonpatch.AddOperation({'op': 'add', 'path': '/foo', 'value': 1})
        self.assertEqual((op.path, op.key), ('', 'foo'))

    def test_numeric_object_keys_become_ints(self):
        # get_part can't tell array indices from object keys, so it converts
        # every part that int() accepts; path_split keeps the exact keys
        op = jsonpatch.RemoveOperation({'op': 'remove', 'path': '/a/01/1_0'})
        self.assertEqual((op.get_part(1), op.key), (1, 10))
        self.assertEqual(jsonpatch.path_split(op.location),
                         ('a', '01', '1_0'))
        op = jsonpatch.MoveOperation(
            {'op': 'move', 'from': '/a/01/1_0', 'path': '/b'})
        self.assertEqual((op.get_from_part(1), op.from_key), (1, 10))

    def test_path_is_escaped(self):
        op = jsonpatch.RemoveOperation({'op': 'remove', 'path': '/a~1b/~0/c'})
        self.assertEqual((op.path, op.key), ('/a~1b/~0', 'c'))
        op = jsonpatch.MoveOperation(
            {'op': 'move', 'from': '/a~1b/~0/c', 'path': '/d'})
        self.assertEqual((op.from_path, op.from_key), ('/a~1b/~0', 'c'))

    def test_path_of_root(self):
        op = jsonpatch.ReplaceOperation({'op': 'replace', 'path': '',
                                         'value': 1})
        self.assertEqual(op.path, '')

    def test_path_with_custom_syntax(self):
        op = jsonpatch.RemoveOperation({'op': 'remove', 'path': 'a.0.b'},
                                       pointer_cls=DotJsonPointer)
        self.assertEqual((op.path, op.key), ('a.0', 'b'))
        op = jsonpatch.MoveOperation(
            {'op': 'move', 'from': 'a.1.b', 'path': 'c'},
            pointer_cls=DotJsonPointer)
        self.assertEqual((op.from_path, op.from_key), ('a.1', 'b'))
        self.assertEqual((op.path, op.key), ('', 'c'))

    def test_set_key(self):
        operation = {'op': 'add', 'path': '/foo/1', 'value': 9}
        op = jsonpatch.AddOperation(operation)
        op.key = 0
        # the operation that was passed is changed as well
        self.assertEqual(operation['path'], '/foo/0')
        self.assertEqual((op.location, op.pointer.path), ('/foo/0', '/foo/0'))
        self.assertEqual(op.apply({'foo': [1, 2]}), {'foo': [9, 1, 2]})

        # the new part is escaped in the path
        op.key = 'a/b'
        self.assertEqual(operation['path'], '/foo/a~1b')
        self.assertEqual(op.key, 'a/b')

    def test_set_part(self):
        operation = {'op': 'replace', 'path': '/a/0/b', 'value': 9}
        op = jsonpatch.ReplaceOperation(operation)
        op.set_part(1, 1)
        self.assertEqual(operation['path'], '/a/1/b')
        self.assertEqual(op.location, '/a/1/b')
        self.assertEqual(op.apply({'a': [{'b': 1}, {'b': 2}]}),
                         {'a': [{'b': 1}, {'b': 9}]})

    def test_from_path_and_key(self):
        op = jsonpatch.MoveOperation({'op': 'move', 'from': '/a/1/b', 'path': '/c'})
        self.assertEqual(op.from_path, '/a/1')
        self.assertEqual(op.from_key, 'b')
        self.assertEqual([op.get_from_part(i) for i in range(3)], ['a', 1, 'b'])
        self.assertEqual((op.path, op.key), ('', 'c'))

    def test_set_from_key(self):
        operation = {'op': 'move', 'from': '/a/1', 'path': '/b'}
        op = jsonpatch.MoveOperation(operation)
        op.from_key = 0
        self.assertEqual(operation, {'op': 'move', 'from': '/a/0', 'path': '/b'})
        self.assertEqual(op.apply({'a': ['x', 'y']}), {'a': ['y'], 'b': 'x'})

        # the new part is escaped in 'from', and 'path' is kept
        op.set_from_part(0, 'c/d')
        self.assertEqual(operation, {'op': 'move', 'from': '/c~1d/0', 'path': '/b'})
        self.assertEqual(op.apply({'c/d': ['x']}), {'c/d': [], 'b': 'x'})

    def test_from_path_with_pointer_object(self):
        for pointer_cls in (jsonpointer.JsonPointer, CustomJsonPointer):
            with self.subTest(pointer_cls=pointer_cls):
                op = jsonpatch.MoveOperation(
                    {'op': 'move', 'from': pointer_cls('/a/1/b'), 'path': '/c'},
                    pointer_cls=pointer_cls)
                self.assertEqual(op.from_path, '/a/1')

    def test_from_parts_with_pointer_object(self):
        for pointer_cls in (jsonpointer.JsonPointer, CustomJsonPointer):
            with self.subTest(pointer_cls=pointer_cls):
                op = jsonpatch.MoveOperation(
                    {'op': 'move', 'from': pointer_cls('/a/1/b'), 'path': '/c'},
                    pointer_cls=pointer_cls)
                self.assertEqual(op.from_key, 'b')
                self.assertEqual(op.get_from_part(1), 1)

    def test_set_from_key_with_pointer_object(self):
        for pointer_cls in (jsonpointer.JsonPointer, CustomJsonPointer):
            with self.subTest(pointer_cls=pointer_cls):
                operation = {'op': 'move', 'from': pointer_cls('/a/1'),
                             'path': '/b'}
                op = jsonpatch.MoveOperation(operation, pointer_cls=pointer_cls)
                op.from_key = 0
                self.assertEqual(operation['from'], '/a/0')
                self.assertEqual(op.apply({'a': ['x', 'y']}),
                                 {'a': ['y'], 'b': 'x'})


class CustomJsonPointer(jsonpointer.JsonPointer):
    pass


class PrefixJsonPointer(jsonpointer.JsonPointer):
    def __init__(self, pointer):
        super(PrefixJsonPointer, self).__init__('/foo/bar' + pointer)


class PathUtilityTests(unittest.TestCase):
    """ path_split and path_join convert between paths and their parts """

    def test_split(self):
        self.assertEqual(jsonpatch.path_split('/foo/bar'), ('foo', 'bar'))

    def test_split_array_index_is_str(self):
        self.assertEqual(jsonpatch.path_split('/foo/0/-'), ('foo', '0', '-'))

    def test_split_unescapes(self):
        self.assertEqual(jsonpatch.path_split('/a~1b/c~0d/~01'),
                         ('a/b', 'c~d', '~1'))

    def test_split_root(self):
        self.assertEqual(jsonpatch.path_split(''), ())

    def test_split_empty_key(self):
        self.assertEqual(jsonpatch.path_split('/'), ('',))
        self.assertEqual(jsonpatch.path_split('//a'), ('', 'a'))

    def test_split_invalid(self):
        self.assertRaises(jsonpatch.JsonPointerException,
                          jsonpatch.path_split, 'foo')
        self.assertRaises(jsonpatch.JsonPointerException,
                          jsonpatch.path_split, '/a~2')

    def test_join(self):
        self.assertEqual(jsonpatch.path_join(['foo', 'bar']), '/foo/bar')

    def test_join_int(self):
        self.assertEqual(jsonpatch.path_join(['foo', 0, '-']), '/foo/0/-')

    def test_join_escapes(self):
        self.assertEqual(jsonpatch.path_join(['a/b', 'c~d', '~1']),
                         '/a~1b/c~0d/~01')

    def test_join_root(self):
        self.assertEqual(jsonpatch.path_join([]), '')

    def test_join_iterable(self):
        self.assertEqual(jsonpatch.path_join(iter(('a', 'b'))), '/a/b')

    def test_round_trip(self):
        for path in ('', '/', '/a', '/a/0', '/~0~1/', '/a~1b/~01/-'):
            parts = jsonpatch.path_split(path)
            self.assertEqual(jsonpatch.path_join(parts), path)

    def test_paths_of_generated_patch(self):
        src = {'a/b': {'c~d': [1, 2]}}
        dst = {'a/b': {'c~d': [1, 2, 3]}}
        patch = jsonpatch.make_patch(src, dst)
        self.assertEqual([jsonpatch.path_split(op['path']) for op in patch],
                         [('a/b', 'c~d', '2')])

    def test_join_paths_apply(self):
        doc = {'a/b': {'c~d': [1, 2]}}
        path = jsonpatch.path_join(['a/b', 'c~d', 0])
        res = jsonpatch.apply_patch(doc, [{'op': 'remove', 'path': path}])
        self.assertEqual(res, {'a/b': {'c~d': [2]}})

    def test_custom_pointer_cls(self):
        self.assertEqual(
            jsonpatch.path_split('a.0.b', pointer_cls=DotJsonPointer),
            ('a', '0', 'b'))
        self.assertEqual(
            jsonpatch.path_join(['a', 0, 'b'], pointer_cls=DotJsonPointer),
            'a.0.b')
        self.assertEqual(
            jsonpatch.path_join([], pointer_cls=DotJsonPointer), '')

    def test_custom_pointer_cls_path_only(self):
        # a subclass that only changes how paths are parsed, but doesn't
        # override from_parts, keeps the RFC 6901 syntax
        self.assertEqual(
            jsonpatch.path_join(['baz'], pointer_cls=PrefixJsonPointer),
            '/baz')
        self.assertEqual(
            jsonpatch.path_split('/baz', pointer_cls=PrefixJsonPointer),
            ('foo', 'bar', 'baz'))


class DotJsonPointer(jsonpointer.JsonPointer):
    """ A minimal pointer with a different syntax: 'a.0.b' instead of
    '/a/0/b' (without escaping, so keys must not contain '.') """

    def __init__(self, pointer):
        self.parts = pointer.split('.') if pointer else []

    @classmethod
    def from_parts(cls, parts):
        return cls('.'.join(str(part) for part in parts))

    @property
    def path(self):
        return '.'.join(self.parts)


class StatefulJsonPointer(jsonpointer.JsonPointer):
    """ A pointer whose path property depends on state set in __init__ """

    def __init__(self, pointer):
        super(StatefulJsonPointer, self).__init__(pointer)
        self.suffix = ''

    @property
    def path(self):
        return super(StatefulJsonPointer, self).path + self.suffix


class ArgsJsonPointer(jsonpointer.JsonPointer):
    """ A pointer whose __new__ requires the path """

    def __new__(cls, pointer):
        instance = super(ArgsJsonPointer, cls).__new__(cls)
        instance.created_from = pointer
        return instance


class DuckJsonPointer(object):
    """ A pointer class that does not derive from JsonPointer and has no
    from_parts """

    def __init__(self, pointer):
        self._pointer = jsonpointer.JsonPointer(pointer)
        self.parts = self._pointer.parts

    @property
    def path(self):
        return self._pointer.path

    def to_last(self, doc):
        return self._pointer.to_last(doc)


class PointerClassCompatibilityTests(unittest.TestCase):
    """ Pointer classes that don't override from_parts keep getting RFC 6901
    paths from path_join, make_patch and PatchOperation.path, without being
    instantiated by path_join """

    src = {'a': {'b': [1, 2], 'c': 1}}
    dst = {'a': {'b': [1], 'c': 2, 'd': 3}}

    def test_path_join(self):
        for cls in (StatefulJsonPointer, ArgsJsonPointer, DuckJsonPointer,
                    PrefixJsonPointer, CustomJsonPointer):
            with self.subTest(pointer_cls=cls):
                self.assertEqual(
                    jsonpatch.path_join(['a~', 0], pointer_cls=cls),
                    '/a~0/0')

    def test_make_patch(self):
        expected = jsonpatch.make_patch(self.src, self.dst).patch
        for cls in (StatefulJsonPointer, ArgsJsonPointer, DuckJsonPointer):
            with self.subTest(pointer_cls=cls):
                patch = jsonpatch.make_patch(self.src, self.dst,
                                             pointer_cls=cls)
                self.assertEqual(patch.patch, expected)
                self.assertEqual(patch.apply(self.src), self.dst)

    def test_operation_path(self):
        for cls in (StatefulJsonPointer, ArgsJsonPointer):
            with self.subTest(pointer_cls=cls):
                op = jsonpatch.MoveOperation(
                    {'op': 'move', 'from': '/a/0/b', 'path': '/c/d'},
                    pointer_cls=cls)
                self.assertEqual((op.path, op.from_path), ('/c', '/a/0'))


class CustomPathSyntaxTests(unittest.TestCase):
    """ Patches created by diffing use the syntax of their pointer_cls """

    src = {'a': {'b': 1, 'gone': 0, 'l': [1, 2, 3]},
           'old': {'x': [1, 2, 3, 4]}}
    dst = {'a': {'b': 2, 'new': 3, 'l': [1, 3, 9]},
           'moved': {'x': [1, 2, 3, 4]}}

    expected = [
        {'op': 'move', 'from': 'old', 'path': 'moved'},
        {'op': 'remove', 'path': 'a.gone'},
        {'op': 'add', 'path': 'a.new', 'value': 3},
        {'op': 'replace', 'path': 'a.b', 'value': 2},
        {'op': 'remove', 'path': 'a.l.1'},
        {'op': 'add', 'path': 'a.l.2', 'value': 9},
    ]

    def assert_patch(self, patch, expected):
        self.assertEqual(patch.patch, expected)
        self.assertIs(patch.pointer_cls, DotJsonPointer)
        self.assertEqual(patch.apply(self.src), self.dst)

    def test_make_patch(self):
        patch = jsonpatch.make_patch(self.src, self.dst,
                                     pointer_cls=DotJsonPointer)
        self.assert_patch(patch, self.expected)

    def test_from_diff(self):
        patch = jsonpatch.JsonPatch.from_diff(self.src, self.dst,
                                              pointer_cls=DotJsonPointer)
        self.assert_patch(patch, self.expected)

    def test_from_diff_without_optimization(self):
        patch = jsonpatch.JsonPatch.from_diff(self.src, self.dst,
                                              optimization=False,
                                              pointer_cls=DotJsonPointer)
        self.assertEqual(patch.apply(self.src), self.dst)
        for op in patch:
            self.assertNotIn('/', op['path'])

    def test_generate_test_ops(self):
        patch = jsonpatch.make_patch(self.src, self.dst,
                                     pointer_cls=DotJsonPointer,
                                     generate_test_ops=True)
        self.assert_patch(patch, [
            {'op': 'move', 'from': 'old', 'path': 'moved'},
            {'op': 'test', 'path': 'a.gone', 'value': 0},
            {'op': 'remove', 'path': 'a.gone'},
            {'op': 'add', 'path': 'a.new', 'value': 3},
            {'op': 'test', 'path': 'a.b', 'value': 1},
            {'op': 'replace', 'path': 'a.b', 'value': 2},
            {'op': 'test', 'path': 'a.l.1', 'value': 2},
            {'op': 'remove', 'path': 'a.l.1'},
            {'op': 'add', 'path': 'a.l.2', 'value': 9},
        ])

    def test_replace_merged_from_remove_and_add(self):
        src = {'a': [{'k': 1}]}
        dst = {'a': [2]}
        patch = jsonpatch.make_patch(src, dst, pointer_cls=DotJsonPointer)
        self.assertEqual(patch.patch,
                         [{'op': 'replace', 'path': 'a.0', 'value': 2}])
        self.assertEqual(patch.apply(src), dst)

    def test_root(self):
        patch = jsonpatch.make_patch([1], {'a': 1},
                                     pointer_cls=DotJsonPointer)
        self.assertEqual(patch.patch,
                         [{'op': 'replace', 'path': '', 'value': {'a': 1}}])

    def test_paths_split(self):
        patch = jsonpatch.make_patch(self.src, self.dst,
                                     pointer_cls=DotJsonPointer)
        self.assertEqual(
            [jsonpatch.path_split(op['path'], pointer_cls=DotJsonPointer)
             for op in patch],
            [('moved',), ('a', 'gone'), ('a', 'new'), ('a', 'b'),
             ('a', 'l', '1'), ('a', 'l', '2')])


class CustomJsonPointerTests(unittest.TestCase):

    def test_json_patch_from_string(self):
        patch = '[{"op": "add", "path": "/baz", "value": "qux"}]'
        res = jsonpatch.JsonPatch.from_string(
            patch, pointer_cls=CustomJsonPointer,
        )
        self.assertEqual(res.pointer_cls, CustomJsonPointer)

    def test_json_patch_from_object(self):
        patch = [{'op': 'add', 'path': '/baz', 'value': 'qux'}]
        res = jsonpatch.JsonPatch(
            patch, pointer_cls=CustomJsonPointer,
        )
        self.assertEqual(res.pointer_cls, CustomJsonPointer)

    def test_json_patch_from_diff(self):
        old = {'foo': 'bar'}
        new = {'foo': 'baz'}
        res = jsonpatch.JsonPatch.from_diff(
            old, new, pointer_cls=CustomJsonPointer,
        )
        self.assertEqual(res.pointer_cls, CustomJsonPointer)

    def test_apply_patch_from_string(self):
        obj = {'foo': 'bar'}
        patch = '[{"op": "add", "path": "/baz", "value": "qux"}]'
        res = jsonpatch.apply_patch(
            obj, patch,
            pointer_cls=CustomJsonPointer,
        )
        self.assertTrue(obj is not res)
        self.assertTrue('baz' in res)
        self.assertEqual(res['baz'], 'qux')

    def test_apply_patch_from_object(self):
        obj = {'foo': 'bar'}
        res = jsonpatch.apply_patch(
            obj, [{'op': 'add', 'path': '/baz', 'value': 'qux'}],
            pointer_cls=CustomJsonPointer,
        )
        self.assertTrue(obj is not res)

    def test_make_patch(self):
        src = {'foo': 'bar', 'boo': 'qux'}
        dst = {'baz': 'qux', 'foo': 'boo'}
        patch = jsonpatch.make_patch(
            src, dst, pointer_cls=CustomJsonPointer,
        )
        res = patch.apply(src)
        self.assertTrue(src is not res)
        self.assertEqual(patch.pointer_cls, CustomJsonPointer)
        self.assertTrue(patch._ops)
        for op in patch._ops:
            self.assertIsInstance(op.pointer, CustomJsonPointer)
            self.assertEqual(op.pointer_cls, CustomJsonPointer)

    def test_operations(self):
        operations = [
            (
                jsonpatch.AddOperation, {
                    'op': 'add', 'path': '/foo', 'value': [1, 2, 3]
                }
            ),
            (
                jsonpatch.MoveOperation, {
                    'op': 'move', 'path': '/baz', 'from': '/foo'
                },
            ),
            (
                jsonpatch.RemoveOperation, {
                    'op': 'remove', 'path': '/baz/1'
                },
            ),
            (
                jsonpatch.TestOperation, {
                    'op': 'test', 'path': '/baz', 'value': [1, 3]
                },
            ),
            (
                jsonpatch.ReplaceOperation, {
                    'op': 'replace', 'path': '/baz/0', 'value': 42
                },
            ),
            (
                jsonpatch.RemoveOperation, {
                    'op': 'remove', 'path': '/baz/1'
                },
            )
        ]
        for cls, patch in operations:
            operation = cls(patch, pointer_cls=CustomJsonPointer)
            self.assertEqual(operation.pointer_cls, CustomJsonPointer)
            self.assertIsInstance(operation.pointer, CustomJsonPointer)

    def test_operations_from_patch(self):
        patch = jsonpatch.JsonPatch([
            {'op': 'add', 'path': '/foo', 'value': [1, 2, 3]},
            {'op': 'move', 'path': '/baz', 'from': '/foo'},
            {'op': 'add', 'path': '/baz', 'value': [1, 2, 3]},
            {'op': 'remove', 'path': '/baz/1'},
            {'op': 'test', 'path': '/baz', 'value': [1, 3]},
            {'op': 'replace', 'path': '/baz/0', 'value': 42},
            {'op': 'remove', 'path': '/baz/1'},
        ], pointer_cls=CustomJsonPointer)
        self.assertEqual(patch.apply({}), {'baz': [42]})
        self.assertEqual(patch.pointer_cls, CustomJsonPointer)
        self.assertTrue(patch._ops)
        for op in patch._ops:
            self.assertIsInstance(op.pointer, CustomJsonPointer)
            self.assertEqual(op.pointer_cls, CustomJsonPointer)

    def test_json_patch_with_prefix_pointer(self):
        res = jsonpatch.apply_patch(
            {'foo': {'bar': {}}}, [{'op': 'add', 'path': '/baz', 'value': 'qux'}],
            pointer_cls=PrefixJsonPointer,
        )
        self.assertEqual(res, {'foo': {'bar': {'baz': 'qux'}}})


class ExceptionOperationTests(unittest.TestCase):
    """ The failing operation is attached to raised exceptions """

    def test_conflict_has_operation(self):
        patch = jsonpatch.JsonPatch([{'op': 'remove', 'path': '/missing'}])
        with self.assertRaises(jsonpatch.JsonPatchConflict) as cm:
            patch.apply({'foo': 1})
        self.assertIsInstance(cm.exception.op, jsonpatch.RemoveOperation)
        self.assertEqual(cm.exception.op.location, '/missing')
        self.assertEqual(str(cm.exception),
                         "can't remove a non-existent object 'missing'")

    def test_test_failed_has_operation(self):
        patch = jsonpatch.JsonPatch([{'op': 'test', 'path': '/foo', 'value': 2}])
        with self.assertRaises(jsonpatch.JsonPatchTestFailed) as cm:
            patch.apply({'foo': 1})
        self.assertIsInstance(cm.exception.op, jsonpatch.TestOperation)

    def test_invalid_patch_has_raw_operation(self):
        operation = {'op': 'frobnicate', 'path': '/foo'}
        with self.assertRaises(jsonpatch.InvalidJsonPatch) as cm:
            jsonpatch.apply_patch({}, [operation])
        self.assertIs(cm.exception.op, operation)

    def test_move_failed_add_reports_move_operation(self):
        patch = jsonpatch.JsonPatch(
            [{'op': 'move', 'from': '/foo', 'path': '/bar/5'}])
        with self.assertRaises(jsonpatch.JsonPatchConflict) as cm:
            patch.apply({'foo': 1, 'bar': []})
        self.assertIsInstance(cm.exception.op, jsonpatch.MoveOperation)
        self.assertIs(cm.exception.op.operation, patch.patch[0])

    def test_move_failed_remove_reports_move_operation(self):
        # the value can be read from the immutable tuple, but the internal
        # remove operation fails
        patch = jsonpatch.JsonPatch(
            [{'op': 'move', 'from': '/foo/0', 'path': '/bar'}])
        with self.assertRaises(jsonpatch.JsonPatchConflict) as cm:
            patch.apply({'foo': (1, 2)})
        self.assertIsInstance(cm.exception.op, jsonpatch.MoveOperation)
        self.assertIs(cm.exception.op.operation, patch.patch[0])

    def test_copy_failed_add_reports_copy_operation(self):
        patch = jsonpatch.JsonPatch(
            [{'op': 'copy', 'from': '/foo', 'path': '/bar/5'}])
        with self.assertRaises(jsonpatch.JsonPatchConflict) as cm:
            patch.apply({'foo': 1, 'bar': []})
        self.assertIsInstance(cm.exception.op, jsonpatch.CopyOperation)
        self.assertIs(cm.exception.op.operation, patch.patch[0])

    def test_string_entry_has_raw_operation(self):
        with self.assertRaises(jsonpatch.InvalidJsonPatch) as cm:
            jsonpatch.JsonPatch(['invalid operation'])
        self.assertEqual(cm.exception.op, 'invalid operation')

    def test_op_defaults_to_none(self):
        ex = jsonpatch.JsonPatchException('message')
        self.assertIsNone(ex.op)
        self.assertEqual(str(ex), 'message')


class CustomOperationTests(unittest.TestCase):

    def test_custom_operation(self):

        class IdentityOperation(jsonpatch.PatchOperation):
            def apply(self, obj):
                return obj

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(
                dict(
                    identity=IdentityOperation,
                    **jsonpatch.JsonPatch.operations
                )
            )

        patch = JsonPatch([{'op': 'identity', 'path': '/'}])
        self.assertIn('identity', patch.operations)
        res = patch.apply({})
        self.assertEqual(res, {})


class AtomicApplyTests(unittest.TestCase):

    def assertUnchanged(self, doc, saved):
        # also compares the order of object members
        self.assertEqual(json.dumps(doc), json.dumps(saved))

    def assertRollsBack(self, doc, patch, exc=jsonpatch.JsonPatchException):
        saved = copy.deepcopy(doc)
        with self.assertRaises(exc):
            jsonpatch.apply_patch(doc, patch, in_place=True, atomic=True)
        self.assertUnchanged(doc, saved)

    def test_issue_example(self):
        patch = [
            {'op': 'add', 'path': '/attrs/language', 'value': 'de-DE'},
            {'op': 'add', 'path': '/attrs/country', 'value': 'US'},
            {'op': 'remove', 'path': '/fish'},
            {'op': 'remove', 'path': '/attrs/copyright'},
        ]
        doc = {'attrs': {'copyright': 'me'}}
        attrs = doc['attrs']
        self.assertRollsBack(doc, patch, jsonpatch.JsonPatchConflict)
        self.assertIs(doc['attrs'], attrs)

    def test_not_atomic_by_default(self):
        doc = {'a': 1}
        patch = [{'op': 'replace', 'path': '/a', 'value': 2},
                 {'op': 'test', 'path': '/a', 'value': 3}]
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            jsonpatch.apply_patch(doc, patch, in_place=True)
        self.assertEqual(doc, {'a': 2})

    def test_failed_operations_are_rolled_back(self):
        fail = {'op': 'test', 'path': '/missing', 'value': 1}
        cases = [
            # object members
            ({'a': 1, 'b': 2}, [{'op': 'add', 'path': '/c', 'value': 3}]),
            ({'a': 1, 'b': 2}, [{'op': 'add', 'path': '/a', 'value': 3}]),
            ({'a': 1, 'b': 2, 'c': 3}, [{'op': 'remove', 'path': '/a'}]),
            ({'a': 1, 'b': 2, 'c': 3}, [{'op': 'remove', 'path': '/b'},
                                        {'op': 'remove', 'path': '/a'},
                                        {'op': 'add', 'path': '/b',
                                         'value': 0}]),
            ({'a': 1, 'b': 2}, [{'op': 'replace', 'path': '/a', 'value': 3}]),
            # members added before the first removal from the same object
            ({'a': 1, 'b': 2}, [{'op': 'add', 'path': '/c', 'value': 3},
                                {'op': 'remove', 'path': '/a'}]),
            ({'a': 1, 'b': 2}, [{'op': 'add', 'path': '/c', 'value': 3},
                                {'op': 'remove', 'path': '/c'},
                                {'op': 'remove', 'path': '/a'},
                                {'op': 'add', 'path': '/c', 'value': 4}]),
            # array elements
            ({'l': [1, 2, 3]}, [{'op': 'add', 'path': '/l/-', 'value': 4}]),
            ({'l': [1, 2, 3]}, [{'op': 'add', 'path': '/l/0', 'value': 4}]),
            ({'l': [1, 2, 3]}, [{'op': 'add', 'path': '/l/3', 'value': 4}]),
            ({'l': [1, 2, 3]}, [{'op': 'remove', 'path': '/l/1'}]),
            ({'l': [1, 2, 3]}, [{'op': 'replace', 'path': '/l/2', 'value': 4}]),
            ({'l': [1, 2, 3]}, [{'op': 'add', 'path': '/l/-', 'value': 4},
                                {'op': 'remove', 'path': '/l/0'},
                                {'op': 'remove', 'path': '/l/2'},
                                {'op': 'add', 'path': '/l/-', 'value': 5}]),
            # move and copy
            ({'a': {'x': 1}, 'b': {}},
             [{'op': 'move', 'from': '/a/x', 'path': '/b/y'}]),
            ({'a': 1, 'b': 2}, [{'op': 'move', 'from': '/a', 'path': '/b'}]),
            ({'l': [1, 2, 3, 4]},
             [{'op': 'move', 'from': '/l/0', 'path': '/l/3'}]),
            ({'l': [1, 2, 3, 4]},
             [{'op': 'move', 'from': '/l/3', 'path': '/l/-'}]),
            ({'a': [1], 'b': {}},
             [{'op': 'copy', 'from': '/a', 'path': '/b/c'},
              {'op': 'add', 'path': '/b/c/-', 'value': 2}]),
            # nested changes
            ({'a': {'b': [{'c': 1}]}},
             [{'op': 'add', 'path': '/a/b/0/d', 'value': {'e': []}},
              {'op': 'add', 'path': '/a/b/0/d/e/-', 'value': 1},
              {'op': 'replace', 'path': '/a/b', 'value': None},
              {'op': 'add', 'path': '/a/c', 'value': 1}]),
        ]
        for doc, patch in cases:
            with self.subTest(doc=doc, patch=patch):
                self.assertRollsBack(doc, patch + [fail])

    def test_bounded_deque(self):
        # appending to a full bounded deque drops its first item
        fail = {'op': 'remove', 'path': '/missing'}
        cases = [
            (3, [{'op': 'add', 'path': '/d/-', 'value': 4}]),
            (3, [{'op': 'remove', 'path': '/d/0'},
                 {'op': 'add', 'path': '/d/-', 'value': 4},
                 {'op': 'add', 'path': '/d/-', 'value': 5},
                 {'op': 'replace', 'path': '/d/0', 'value': 6}]),
            (4, [{'op': 'add', 'path': '/d/-', 'value': 4},
                 {'op': 'add', 'path': '/d/-', 'value': 5},
                 {'op': 'move', 'from': '/d/0', 'path': '/d/-'}]),
            (0, [{'op': 'add', 'path': '/d/-', 'value': 4}]),
        ]
        for maxlen, patch in cases:
            with self.subTest(maxlen=maxlen, patch=patch):
                items = [1, 2, 3][:maxlen]

                def make_doc():
                    return {'d': collections.deque(items, maxlen=maxlen)}

                # the same result as without atomic
                expected = jsonpatch.apply_patch(make_doc(), patch,
                                                 in_place=True)
                doc = make_doc()
                res = jsonpatch.apply_patch(doc, patch, in_place=True,
                                            atomic=True)
                self.assertEqual(res, expected)

                doc = make_doc()
                deque = doc['d']
                with self.assertRaises(jsonpatch.JsonPatchPathNotFound):
                    jsonpatch.apply_patch(doc, patch + [fail],
                                          in_place=True, atomic=True)
                self.assertIs(doc['d'], deque)
                self.assertEqual(deque, collections.deque(items))
                self.assertEqual(deque.maxlen, maxlen)

    def test_mapping_order(self):
        # the order of dicts is restored, including dict subclasses
        for cls in (dict, collections.OrderedDict,
                    lambda items: collections.defaultdict(int, items),
                    lambda items: collections.Counter(dict(items))):
            with self.subTest(cls=cls):
                doc = {'m': cls([('a', 1), ('b', 2), ('c', 3)])}
                with self.assertRaises(jsonpatch.JsonPatchPathNotFound):
                    jsonpatch.apply_patch(
                        doc, [{'op': 'remove', 'path': '/m/a'},
                              {'op': 'remove', 'path': '/m/b'},
                              {'op': 'add', 'path': '/m/b', 'value': 4},
                              {'op': 'remove', 'path': '/missing'}],
                        in_place=True, atomic=True)
                self.assertEqual(list(doc['m'].items()),
                                 [('a', 1), ('b', 2), ('c', 3)])

    def test_chain_map(self):
        # a ChainMap only changes its first mapping; restoring the order of
        # its members would add the members of the others to it
        parent = {'b': 2}
        chain = collections.ChainMap({'a': 1, 'c': 3}, parent)
        with self.assertRaises(jsonpatch.JsonPatchPathNotFound):
            jsonpatch.apply_patch(
                {'m': chain}, [{'op': 'remove', 'path': '/m/a'},
                               {'op': 'remove', 'path': '/missing'}],
                in_place=True, atomic=True)
        self.assertEqual(chain.maps, [{'a': 1, 'c': 3}, {'b': 2}])
        self.assertIs(chain.maps[1], parent)

        # replacing a member of another mapping adds it to the first one
        chain = collections.ChainMap({'a': 1}, parent)
        with self.assertRaises(jsonpatch.JsonPatchPathNotFound):
            jsonpatch.apply_patch(
                {'m': chain}, [{'op': 'replace', 'path': '/m/b', 'value': 5},
                               {'op': 'replace', 'path': '/m/b', 'value': 6},
                               {'op': 'remove', 'path': '/missing'}],
                in_place=True, atomic=True)
        self.assertEqual(chain.maps, [{'a': 1}, {'b': 2}])

        # a document restored from a copy
        class ChangesParent(jsonpatch.PatchOperation):
            def apply(self, obj):
                obj['b'] = 5
                obj.maps[1]['b'] = 6
                raise RuntimeError('after a change')

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations, change=ChangesParent))

        first = {'a': 1}
        chain = collections.ChainMap(first, parent)
        with self.assertRaises(RuntimeError):
            JsonPatch([{'op': 'change', 'path': ''}]).apply(
                chain, in_place=True, atomic=True)
        self.assertEqual(chain.maps, [{'a': 1}, {'b': 2}])
        self.assertIs(chain.maps[0], first)
        self.assertIs(chain.maps[1], parent)

    def test_operation_overriding_apply_on_the_instance(self):
        calls = []

        class LoggingRemove(jsonpatch.RemoveOperation):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                apply = self.apply

                def logging_apply(obj):
                    calls.append(self)
                    return apply(obj)

                self.apply = logging_apply

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations, remove=LoggingRemove))

        patch = JsonPatch([{'op': 'add', 'path': '/b', 'value': 2},
                           {'op': 'remove', 'path': '/a'}])
        self.assertFalse(jsonpatch._supports_journal(patch._ops[1]))
        doc = {'a': 1}
        self.assertEqual(patch.apply(doc, in_place=True, atomic=True),
                         {'b': 2})
        self.assertEqual(len(calls), 1)

        patch = JsonPatch([{'op': 'add', 'path': '/b', 'value': 2},
                           {'op': 'remove', 'path': '/a'},
                           {'op': 'remove', 'path': '/missing'}])
        doc = {'a': 1}
        with self.assertRaises(jsonpatch.JsonPatchPathNotFound):
            patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, {'a': 1})
        self.assertEqual(len(calls), 3)

    def test_restores_original_containers(self):
        inner = {'x': [1, 2]}
        doc = {'a': inner, 'b': 1}
        patch = [{'op': 'remove', 'path': '/a'},
                 {'op': 'add', 'path': '/c', 'value': 1},
                 {'op': 'remove', 'path': '/missing'}]
        self.assertRollsBack(doc, patch)
        self.assertIs(doc['a'], inner)

    def test_duck_typed_mapping(self):
        class IndexedObject:
            def __init__(self):
                self.data = {'foo': 1}

            def __getitem__(self, key):
                return self.data[key]

            def __setitem__(self, key, value):
                self.data[key] = value

            def __delitem__(self, key):
                del self.data[key]

        obj = IndexedObject()
        doc = {'obj': obj}
        patch = [{'op': 'remove', 'path': '/obj/foo'},
                 {'op': 'remove', 'path': '/missing'}]
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            jsonpatch.apply_patch(doc, patch, in_place=True, atomic=True)
        self.assertIs(doc['obj'], obj)
        self.assertEqual(obj.data, {'foo': 1})

    def test_rolls_back_json_pointer_errors(self):
        doc = {'a': 1, 'l': [1]}
        patch = [{'op': 'add', 'path': '/b', 'value': 1},
                 {'op': 'remove', 'path': '/l/x'}]
        self.assertRollsBack(doc, patch, jsonpointer.JsonPointerException)

    def test_rolls_back_unexpected_errors(self):
        doc = {'a': {'b': 1}}
        patch = [{'op': 'add', 'path': '/c', 'value': 1},
                 {'op': 'remove', 'path': '/a/b'}]
        original = jsonpatch.RemoveOperation._apply

        def broken(self, obj, journal):
            raise RuntimeError('boom')

        with mock.patch.object(jsonpatch.RemoveOperation, '_apply', broken):
            self.assertRollsBack(doc, patch, RuntimeError)
        self.assertIs(jsonpatch.RemoveOperation._apply, original)

    def test_replaced_root(self):
        doc = {'a': 1}
        patch = [{'op': 'remove', 'path': '/a'},
                 {'op': 'replace', 'path': '', 'value': {'b': []}},
                 {'op': 'add', 'path': '/b/-', 'value': 1},
                 {'op': 'remove', 'path': '/missing'}]
        self.assertRollsBack(doc, patch)

    def test_success(self):
        doc = {'a': 1, 'l': [1, 2]}
        patch = [{'op': 'add', 'path': '/b', 'value': 2},
                 {'op': 'remove', 'path': '/a'},
                 {'op': 'move', 'from': '/l/0', 'path': '/l/-'},
                 {'op': 'test', 'path': '/l', 'value': [2, 1]}]
        expected = jsonpatch.apply_patch(doc, patch)
        res = jsonpatch.apply_patch(doc, patch, in_place=True, atomic=True)
        self.assertIs(res, doc)
        self.assertEqual(res, expected)

    def test_success_replacing_root(self):
        doc = {'a': 1}
        patch = [{'op': 'replace', 'path': '', 'value': [1]}]
        res = jsonpatch.JsonPatch(patch).apply(doc, in_place=True, atomic=True)
        self.assertEqual(res, [1])
        self.assertEqual(doc, {'a': 1})

    def test_without_in_place(self):
        doc = {'a': 1}
        patch = jsonpatch.JsonPatch([{'op': 'remove', 'path': '/a'}])
        self.assertEqual(patch.apply(doc, atomic=True), {})
        self.assertEqual(doc, {'a': 1})
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            patch.apply({}, atomic=True)

    def test_patch_can_be_reapplied(self):
        patch = jsonpatch.JsonPatch([{'op': 'add', 'path': '/a/-', 'value': 1},
                                     {'op': 'test', 'path': '/b', 'value': 1}])
        doc = {'a': [], 'b': 2}
        for _ in range(2):
            with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                patch.apply(doc, in_place=True, atomic=True)
            self.assertEqual(doc, {'a': [], 'b': 2})
        doc['b'] = 1
        patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, {'a': [1], 'b': 1})

    def test_custom_operations(self):
        # The changes of custom operations can't be undone; the patch is
        # checked against a copy first

        class AppendOperation(jsonpatch.PatchOperation):
            def apply(self, obj):
                self.pointer.resolve(obj).append(self.operation['value'])
                return obj

        class LoggingAdd(jsonpatch.AddOperation):
            def _add(self, obj, value, journal=None):
                subobj, part = self.pointer.to_last(obj)
                subobj[part] = value
                return obj

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations,
                append=AppendOperation, add=LoggingAdd))

        for op in ({'op': 'append', 'path': '/l', 'value': 1},
                   {'op': 'add', 'path': '/b', 'value': 1}):
            with self.subTest(op=op):
                doc = {'l': [], 'a': 1}
                patch = JsonPatch([{'op': 'remove', 'path': '/a'}, op,
                                   {'op': 'test', 'path': '/c', 'value': 1}])
                with self.assertRaises(jsonpatch.JsonPatchTestFailed):
                    patch.apply(doc, in_place=True, atomic=True)
                self.assertEqual(doc, {'l': [], 'a': 1})

                patch = JsonPatch([{'op': 'remove', 'path': '/a'}, op])
                expected = patch.apply(doc)
                original = doc['l']
                res = patch.apply(doc, in_place=True, atomic=True)
                self.assertIs(res, doc)
                self.assertIs(res['l'], original)
                self.assertEqual(res, expected)

    def test_custom_operation_failing_on_original(self):
        # the document is restored even if a custom operation fails only on
        # the original document, not on a copy of it
        originals = []

        class FailsOnOriginal(jsonpatch.PatchOperation):
            def apply(self, obj):
                if any(obj is original for original in originals):
                    raise RuntimeError('original document')
                return obj

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations, fail=FailsOnOriginal))

        cases = [
            ({'a': 1, 'b': [1]}, [{'op': 'remove', 'path': '/a'},
                                  {'op': 'add', 'path': '/b/-', 'value': 2}]),
            ([1, {'a': 2}], [{'op': 'add', 'path': '/-', 'value': 0},
                             {'op': 'remove', 'path': '/1/a'}]),
        ]
        for doc, ops in cases:
            with self.subTest(doc=doc):
                originals[:] = [doc]
                saved = copy.deepcopy(doc)
                patch = JsonPatch(ops + [{'op': 'fail', 'path': ''}])
                with self.assertRaises(RuntimeError):
                    patch.apply(doc, in_place=True, atomic=True)
                self.assertUnchanged(doc, saved)

        # sequences that don't support slice assignment
        originals[:] = [collections.deque([1, {'a': 2}])]
        doc = originals[0]
        patch = JsonPatch([{'op': 'add', 'path': '/-', 'value': 0},
                           {'op': 'fail', 'path': ''}])
        with self.assertRaises(RuntimeError):
            patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, collections.deque([1, {'a': 2}]))

        # immutable containers can't change, but their children can
        class ChangesChild(jsonpatch.PatchOperation):
            def apply(self, obj):
                self.pointer.resolve(obj)['a'] = 2
                raise RuntimeError('after a change')

        class ChildPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations, change=ChangesChild))

        class FrozenMapping(Mapping):
            def __init__(self, data):
                self._data = data

            def __getitem__(self, key):
                return self._data[key]

            def __iter__(self):
                return iter(self._data)

            def __len__(self):
                return len(self._data)

        for doc, path in [(({'a': 1}, 'b'), '/0'),
                          (((({'a': 1},),),), '/0/0/0'),
                          (FrozenMapping({'x': {'a': 1}, 'y': 'b'}), '/x')]:
            with self.subTest(doc=doc):
                saved = copy.deepcopy(dict(doc) if isinstance(doc, Mapping)
                                      else doc)
                patch = ChildPatch([{'op': 'change', 'path': path}])
                with self.assertRaises(RuntimeError):
                    patch.apply(doc, in_place=True, atomic=True)
                self.assertEqual(
                    dict(doc) if isinstance(doc, Mapping) else doc, saved)

        # nothing can be changed in place in a scalar document
        originals[:] = ['scalar']
        patch = JsonPatch([{'op': 'fail', 'path': ''}])
        with self.assertRaises(RuntimeError):
            patch.apply('scalar', in_place=True, atomic=True)

    def test_add_subclass_without_journal_parameter(self):
        # _add was called without a journal before atomic application
        class OldAdd(jsonpatch.AddOperation):
            def _add(self, obj, value):
                return super()._add(obj, value)

        class JsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations, add=OldAdd))

        patch = JsonPatch([{'op': 'add', 'path': '/a', 'value': 1}])
        self.assertEqual(patch.apply({}), {'a': 1})
        doc = {}
        self.assertEqual(patch.apply(doc, in_place=True, atomic=True),
                         {'a': 1})
        self.assertEqual(doc, {'a': 1})

    def test_remove_missing_member_of_defaultdict(self):
        # reading a missing member of a defaultdict creates it
        for atomic in (False, True):
            with self.subTest(atomic=atomic):
                doc = collections.defaultdict(int, a=1)
                with self.assertRaises(jsonpatch.JsonPatchConflict):
                    jsonpatch.apply_patch(
                        doc, [{'op': 'remove', 'path': '/missing'}],
                        in_place=True, atomic=atomic)
                self.assertEqual(doc, {'a': 1})

    def test_supports_journal(self):
        patch = jsonpatch.JsonPatch([
            {'op': op, 'path': '/a', 'from': '/b', 'value': 1}
            for op in jsonpatch.JsonPatch.operations])
        self.assertTrue(all(map(jsonpatch._supports_journal, patch._ops)))

        class OwnApply(jsonpatch.ReplaceOperation):
            def apply(self, obj):
                return obj

        class OwnInternalApply(jsonpatch.ReplaceOperation):
            def _apply(self, obj, journal):
                return obj

        class NotAnOperation(object):
            def __init__(self, operation, pointer_cls=None):
                pass

        for cls in (OwnApply, OwnInternalApply, NotAnOperation):
            with self.subTest(cls=cls):
                op = cls({'op': 'replace', 'path': '/a', 'value': 1})
                self.assertFalse(jsonpatch._supports_journal(op))


class ScriptRunner:
    """ Runs the command line programs of this checkout """

    def run_python(self, code, *args, stdin='', utf8=True, cwd=None):
        here = os.path.dirname(os.path.abspath(__file__))
        # the scripts have to import this jsonpatch, not an installed one
        pythonpath = [here] + [p for p in [os.environ.get('PYTHONPATH')] if p]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(pythonpath),
                   PYTHONUTF8='1')
        if not utf8:
            # Exercise locale-dependent file I/O while keeping pipes in UTF-8.
            env.update(PYTHONUTF8='0', PYTHONIOENCODING='utf-8',
                       LC_ALL='C', PYTHONCOERCECLOCALE='0')
        return subprocess.run(
            [sys.executable, '-c', code] + list(args),
            input=stdin, capture_output=True, encoding='utf-8', env=env,
            cwd=cwd)

    def run_script(self, script, *args, stdin='', utf8=True, cwd=None):
        return self.run_python(
            'import jsonpatch_cli; jsonpatch_cli.{0}_main()'.format(script),
            *args, stdin=stdin, utf8=utf8, cwd=cwd)


class CommandLineTests(ScriptRunner, unittest.TestCase):
    """ The jsondiff and jsonpatch command line programs """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, name, value, ensure_ascii=True):
        path = os.path.join(self.dir, name)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=ensure_ascii)
        return path

    def read(self, path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    def test_jsondiff(self):
        src = self.write('a.json', {'a': [1, 2], 'b': 0})
        dst = self.write('b.json', {'a': [1, 2, 3], 'c': 100})
        res = self.run_script('jsondiff', src, dst)
        # like diff, it exits with 1 if the files differ
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(res.stdout.count('\n'), 1)
        patch = json.loads(res.stdout)
        self.assertEqual(jsonpatch.apply_patch(self.read(src), patch), self.read(dst))

    def test_jsondiff_equal_files(self):
        src = self.write('a.json', {'a': [1, 2]})
        dst = self.write('b.json', {'a': [1, 2]})
        res = self.run_script('jsondiff', src, dst)
        self.assertEqual((res.returncode, res.stdout), (0, ''), res.stderr)

    def assert_error(self, res, program, *parts):
        """ The program failed with a one-line message containing parts """
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(res.stdout, '')
        self.assertEqual(res.stderr.count('\n'), 1, res.stderr)
        self.assertTrue(res.stderr.startswith(program + ': error: '), res.stderr)
        for part in parts:
            self.assertIn(part, res.stderr)

    def test_jsondiff_reports_invalid_json(self):
        src = self.write('a.json', {'a': 1})
        dst = os.path.join(self.dir, 'b.json')
        with open(dst, 'w', encoding='utf-8') as f:
            f.write('{"a": ')
        for files in ((src, dst), (dst, src)):
            with self.subTest(files=files):
                res = self.run_script('jsondiff', *files)
                self.assert_error(res, 'jsondiff', 'b.json', 'line 1 column 7')

    def test_jsondiff_reports_invalid_utf8(self):
        src = self.write('a.json', {'a': 1})
        dst = os.path.join(self.dir, 'b.json')
        with open(dst, 'wb') as f:
            f.write(b'"\xff"')
        res = self.run_script('jsondiff', src, dst)
        self.assert_error(res, 'jsondiff', 'b.json', 'utf-8')

    def test_jsonpatch_reports_failing_patch(self):
        doc = self.write('doc.json', {'a': 1})
        cases = [
            ([{'op': 'remove', 'path': '/b'}], "can't remove a non-existent object 'b'"),
            ([{'op': 'test', 'path': '/a', 'value': 2}], 'is not equal to tested value'),
            ([{'op': 'remove', 'path': '/b/c'}], "member 'b' not found"),
            ([{'op': 'frobnicate', 'path': '/a'}], "Unknown operation 'frobnicate'"),
            ({'op': 'remove', 'path': '/a'}, 'sequence of operations'),
        ]
        for patch, message in cases:
            with self.subTest(patch=patch):
                res = self.run_script('jsonpatch', doc, self.write('patch.json', patch))
                self.assert_error(res, 'jsonpatch', message)

    def test_jsonpatch_reports_invalid_json(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [])
        broken = os.path.join(self.dir, 'broken.json')
        with open(broken, 'w', encoding='utf-8') as f:
            f.write('[')
        res = self.run_script('jsonpatch', broken, patch)
        self.assert_error(res, 'jsonpatch', 'broken.json', 'line 1 column 2')
        res = self.run_script('jsonpatch', doc, broken)
        self.assert_error(res, 'jsonpatch', 'broken.json', 'line 1 column 2')
        res = self.run_script('jsonpatch', doc, stdin='[')
        self.assert_error(res, 'jsonpatch', '<stdin>', 'line 1 column 2')

    def test_jsonpatch_reports_invalid_json_of_unnamed_stream(self):
        doc = self.write('doc.json', {'a': 1})
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args([doc])
        self.addCleanup(args.ORIGINAL.close)
        # a stream without a name, as sys.stdin can be replaced by
        args.PATCH = io.StringIO('[')
        with mock.patch.object(parser, 'parse_args', return_value=args), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as caught:
                jsonpatch_cli.jsonpatch_main()
        self.assertEqual(caught.exception.code, 2)
        self.assertTrue(stderr.getvalue().startswith('jsonpatch: error: <input>: '),
                        stderr.getvalue())

    def test_jsonpatch_reports_output_error(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [])
        failure = PermissionError(13, 'Permission denied', 'doc.json')
        with mock.patch('sys.argv', ['jsonpatch', '-i', doc, patch]), \
                mock.patch('os.replace', side_effect=failure), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as caught:
                jsonpatch_cli.jsonpatch_main()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(stderr.getvalue(),
                         "jsonpatch: error: [Errno 13] Permission denied: 'doc.json'\n")
        self.assertEqual(self.read(doc), {'a': 1})

    def test_interrupt_is_not_reported(self):
        for main, name in ((jsonpatch_cli.jsondiff_main, 'diff_files'),
                           (jsonpatch_cli.jsonpatch_main, 'patch_files')):
            with self.subTest(program=name):
                with mock.patch.object(jsonpatch_cli, name, side_effect=KeyboardInterrupt), \
                        contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as caught:
                        main()
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(stderr.getvalue(), '')

    def test_jsondiff_closes_inputs(self):
        for target in (1, 2):
            with self.subTest(target=target):
                src = self.write('a.json', {'a': 1})
                dst = self.write('b.json', {'a': target})
                parser = jsonpatch_cli.jsondiff_parser
                args = parser.parse_args([src, dst])
                self.addCleanup(args.FILE1.close)
                self.addCleanup(args.FILE2.close)
                output = io.StringIO()
                with mock.patch.object(parser, 'parse_args', return_value=args), \
                        contextlib.redirect_stdout(output):
                    if target == 1:
                        jsonpatch_cli.diff_files()
                        self.assertEqual(output.getvalue(), '')
                    else:
                        with self.assertRaises(SystemExit) as caught:
                            jsonpatch_cli.diff_files()
                        self.assertEqual(caught.exception.code, 1)
                        self.assertEqual(jsonpatch.apply_patch({'a': 1}, json.loads(output.getvalue())),
                                         {'a': target})
                self.assertTrue(args.FILE1.closed)
                self.assertTrue(args.FILE2.closed)

    def test_jsondiff_closes_both_inputs_after_parse_error(self):
        for invalid in (0, 1):
            with self.subTest(invalid=invalid):
                paths = [self.write('a.json', {}), self.write('b.json', {})]
                with open(paths[invalid], 'w', encoding='utf-8') as f:
                    f.write('{')
                parser = jsonpatch_cli.jsondiff_parser
                args = parser.parse_args(paths)
                self.addCleanup(args.FILE1.close)
                self.addCleanup(args.FILE2.close)
                with mock.patch.object(parser, 'parse_args', return_value=args):
                    with self.assertRaises(ValueError) as caught:
                        jsonpatch_cli.diff_files()
                self.assertIsInstance(caught.exception.__cause__, json.JSONDecodeError)
                self.assertIn(os.path.basename(paths[invalid]), str(caught.exception))
                self.assertTrue(args.FILE1.closed)
                self.assertTrue(args.FILE2.closed)

    def test_jsondiff_keeps_stdin_open(self):
        for stdin_first in (False, True):
            with self.subTest(stdin_first=stdin_first):
                path = self.write('a.json', {'a': 1})
                stdin = io.StringIO('{"a": 1}')
                self.addCleanup(stdin.close)
                parser = jsonpatch_cli.jsondiff_parser
                with mock.patch.object(sys, 'stdin', stdin):
                    args = parser.parse_args(['-', path] if stdin_first else [path, '-'])
                    owned = args.FILE2 if stdin_first else args.FILE1
                    self.addCleanup(owned.close)
                    with mock.patch.object(parser, 'parse_args', return_value=args), \
                            contextlib.redirect_stdout(io.StringIO()):
                        jsonpatch_cli.diff_files()
                self.assertFalse(stdin.closed)
                self.assertTrue(owned.closed)

    def test_jsondiff_indent(self):
        src = self.write('a.json', {'a': 1})
        dst = self.write('b.json', {'b': 1})
        res = self.run_script('jsondiff', '--indent', '2', src, dst)
        patch = jsonpatch.make_patch({'a': 1}, {'b': 1}).patch
        self.assertEqual(res.stdout, json.dumps(patch, indent=2) + '\n')

    def test_jsondiff_test_ops(self):
        src = self.write('a.json', {'a': 1, 'b': 2})
        dst = self.write('b.json', {'a': 3})
        for option in ('-t', '--test-ops'):
            with self.subTest(option=option):
                res = self.run_script('jsondiff', option, src, dst)
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertEqual(json.loads(res.stdout), [
                    {'op': 'test', 'path': '/b', 'value': 2},
                    {'op': 'remove', 'path': '/b'},
                    {'op': 'test', 'path': '/a', 'value': 1},
                    {'op': 'replace', 'path': '/a', 'value': 3},
                ])

    def test_jsondiff_preserve_unicode(self):
        src = self.write('a.json', {'a': 'x'})
        dst = self.write('b.json', {'a': 'ä'})
        self.assertIn('"\\u00e4"', self.run_script('jsondiff', src, dst).stdout)
        self.assertIn('"ä"', self.run_script('jsondiff', '-u', src, dst).stdout)

    def test_jsondiff_utf8_files_without_utf8_mode(self):
        src = self.write('a.json', {'a': 'old', 'unchanged': 'ä'},
                         ensure_ascii=False)
        dst = self.write('b.json', {'a': '🚀', 'unchanged': 'ä'},
                         ensure_ascii=False)
        res = self.run_script('jsondiff', src, dst, utf8=False)
        self.assertEqual(res.returncode, 1, res.stderr)
        patch = json.loads(res.stdout)
        self.assertEqual(patch, [{'op': 'replace', 'path': '/a', 'value': '🚀'}])
        self.assertEqual(jsonpatch.apply_patch(self.read(src), patch),
                         self.read(dst))

    def test_jsondiff_utf8_bom_files(self):
        for path, value in (('a.json', {'a': 1}), ('b.json', {'a': 2})):
            with open(os.path.join(self.dir, path), 'w', encoding='utf-8-sig') as f:
                json.dump(value, f)
        src = os.path.join(self.dir, 'a.json')
        dst = os.path.join(self.dir, 'b.json')
        res = self.run_script('jsondiff', src, dst)
        # like diff, it exits with 1 if the files differ
        self.assertEqual(res.returncode, 1, res.stderr)
        patch = json.loads(res.stdout)
        self.assertEqual(jsonpatch.apply_patch({'a': 1}, patch), {'a': 2})

    def test_jsondiff_utf8_bom_from_stdin(self):
        path = self.write('doc.json', {'a': 1})
        for args in (('-', path), (path, '-')):
            with self.subTest(args=args):
                res = self.run_script('jsondiff', *args, stdin='\ufeff{"a": 1}')
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, '')

    def test_jsonpatch_utf8_bom_files(self):
        doc = os.path.join(self.dir, 'doc.json')
        patch = os.path.join(self.dir, 'patch.json')
        with open(doc, 'w', encoding='utf-8-sig') as f:
            json.dump({'a': 1}, f)
        with open(patch, 'w', encoding='utf-8-sig') as f:
            json.dump([{'op': 'replace', 'path': '/a', 'value': 2}], f)
        res = self.run_script('jsonpatch', doc, patch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {'a': 2})

    def test_jsonpatch(self):
        doc = self.write('doc.json', {'a': [1, 2], 'b': 0})
        patch = self.write('patch.json', [{'op': 'add', 'path': '/a/-', 'value': 3},
                                          {'op': 'remove', 'path': '/b'}])
        res = self.run_script('jsonpatch', doc, patch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {'a': [1, 2, 3]})
        self.assertEqual(self.read(doc), {'a': [1, 2], 'b': 0})

    def test_jsonpatch_patch_from_stdin(self):
        doc = self.write('doc.json', {'a': 1})
        res = self.run_script('jsonpatch', doc,
                              stdin='[{"op": "replace", "path": "/a", "value": 2}]')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {'a': 2})

    def test_jsonpatch_utf8_bom_from_stdin(self):
        original = {'a': 1}
        operations = [{'op': 'replace', 'path': '/a', 'value': 2}]
        doc = self.write('doc.json', original)
        patch = self.write('patch.json', operations)
        for args, data in ((('-', patch), original),
                           ((doc,), operations), ((doc, '-'), operations)):
            with self.subTest(args=args):
                res = self.run_script('jsonpatch', *args,
                                      stdin='\ufeff' + json.dumps(data))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(json.loads(res.stdout), {'a': 2})

    def test_jsonpatch_rejects_invalid_patch_text_before_in_place_write(self):
        remove = '[{"op":"remove","path":"/keep"}]'
        for patch in ('[{"op":"test","op":"remove","path":"/keep","value":13}]',
                      json.dumps(remove)):
            for use_stdin in (False, True):
                with self.subTest(patch=patch, stdin=use_stdin):
                    doc = self.write('doc.json', {'keep': 7})
                    with open(doc, 'rb') as f:
                        original = f.read()
                    if use_stdin:
                        res = self.run_script('jsonpatch', '-i', doc, stdin=patch)
                    else:
                        path = os.path.join(self.dir, 'patch.json')
                        with open(path, 'w', encoding='utf-8') as f:
                            f.write(patch)
                        res = self.run_script('jsonpatch', '-i', doc, path)
                    self.assert_error(res, 'jsonpatch')
                    with open(doc, 'rb') as f:
                        self.assertEqual(f.read(), original)

    def test_jsonpatch_utf8_files_without_utf8_mode(self):
        doc = self.write('doc.json', {'a': 'ä'}, ensure_ascii=False)
        patch = self.write('patch.json', [
            {'op': 'test', 'path': '/a', 'value': 'ä'},
            {'op': 'replace', 'path': '/a', 'value': '🚀'},
        ], ensure_ascii=False)
        res = self.run_script('jsonpatch', doc, patch, utf8=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {'a': '🚀'})
        self.assertEqual(self.read(doc), {'a': 'ä'})

    def test_jsonpatch_indent_preserve_unicode(self):
        doc = self.write('doc.json', {'a': 'x'})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 'ä'}])
        res = self.run_script('jsonpatch', '--indent', '2', doc, patch)
        self.assertEqual(res.stdout, json.dumps({'a': 'ä'}, indent=2) + '\n')
        res = self.run_script('jsonpatch', '-u', doc, patch)
        self.assertEqual(res.stdout, '{"a": "ä"}\n')

    def test_jsonpatch_in_place(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        res = self.run_script('jsonpatch', '-i', doc, patch)
        self.assertEqual((res.returncode, res.stdout), (0, ''), res.stderr)
        self.assertEqual(self.read(doc), {'a': 2})
        # the temporary file has been moved over the original
        self.assertEqual(sorted(os.listdir(self.dir)), ['doc.json', 'patch.json'])

    def test_jsonpatch_in_place_rejects_standard_input_as_original(self):
        patch = self.write('patch.json', [])
        for stdin in ('{}', 'invalid JSON'):
            with self.subTest(stdin=stdin):
                res = self.run_script('jsonpatch', '--in-place', '-', patch,
                                      stdin=stdin, cwd=self.dir)
                self.assertEqual((res.returncode, res.stdout), (2, ''), res.stderr)
                self.assertEqual(res.stderr, 'jsonpatch: error: --in-place requires ORIGINAL to be a file\n')
                self.assertEqual(os.listdir(self.dir), ['patch.json'])

    def test_jsonpatch_in_place_utf8_without_utf8_mode(self):
        for atomic in (True, False):
            with self.subTest(atomic=atomic):
                doc = self.write('doc.json', {'a': 'old'})
                patch = self.write('patch.json', [
                    {'op': 'replace', 'path': '/a', 'value': '🚀'},
                ])
                if atomic:
                    code = 'import jsonpatch_cli; jsonpatch_cli.jsonpatch_main()'
                else:
                    code = (
                        'from unittest import mock\n'
                        'import jsonpatch_cli\n'
                        'with mock.patch("tempfile.mkstemp", side_effect=OSError):\n'
                        '    jsonpatch_cli.jsonpatch_main()\n'
                    )
                res = self.run_python(code, '-i', '-u', doc, patch, utf8=False)
                self.assertEqual((res.returncode, res.stdout), (0, ''), res.stderr)
                self.assertEqual(self.read(doc), {'a': '🚀'})
                self.assertEqual(sorted(os.listdir(self.dir)),
                                 ['doc.json', 'patch.json'])

    # 2026-10-11: Windows cannot replace the original while its input is open.
    def test_jsonpatch_in_place_closes_original_before_replace(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args(['-i', doc, patch])
        self.addCleanup(args.ORIGINAL.close)
        self.addCleanup(args.PATCH.close)
        replace = os.replace

        def replace_closed_original(source, target):
            self.assertTrue(args.ORIGINAL.closed)
            return replace(source, target)

        with mock.patch.object(parser, 'parse_args', return_value=args), \
                mock.patch('os.replace', side_effect=replace_closed_original):
            jsonpatch_cli.patch_files()
        self.assertEqual(self.read(doc), {'a': 2})

    @unittest.skipUnless(os.name == 'posix', 'needs POSIX file permissions')
    def test_jsonpatch_in_place_keeps_permissions(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        os.chmod(doc, 0o640)
        res = self.run_script('jsonpatch', '-i', doc, patch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(doc).st_mode), 0o640)

    def test_jsonpatch_in_place_backup(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        res = self.run_script('jsonpatch', '-i', '-b', doc, patch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read(doc), {'a': 2})
        self.assertEqual(self.read(doc + '.orig'), {'a': 1})

    def test_jsonpatch_in_place_cleans_temp_on_output_error(self):
        for phase in ('dump', 'newline', 'close', 'dump_and_close'):
            with self.subTest(phase=phase):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                self.dir = tmp.name
                doc = self.write('doc.json', {'a': 1})
                patch = self.write('patch.json', [])
                args = jsonpatch_cli.jsonpatch_parser.parse_args(['-i', doc, patch])
                self.addCleanup(args.ORIGINAL.close)
                self.addCleanup(args.PATCH.close)
                failure = OSError('output failed')
                opened = []
                fdopen = os.fdopen

                def open_output(fd, mode, **kwargs):
                    stream = fdopen(fd, mode, **kwargs)
                    self.addCleanup(stream.close)
                    opened.append(stream)
                    proxy = mock.Mock(wraps=stream)
                    if phase == 'newline':
                        proxy.write.side_effect = lambda value: (
                            stream.write(value) if value != '\n' else fail())
                    if phase in ('close', 'dump_and_close'):
                        def close():
                            stream.close()
                            raise failure if phase == 'close' else OSError('close failed')
                        proxy.close.side_effect = close
                    return proxy

                def fail():
                    raise failure

                def dump(value, stream, **kwargs):
                    stream.write('{')
                    if phase in ('dump', 'dump_and_close'):
                        raise failure

                with mock.patch.object(jsonpatch_cli.jsonpatch_parser, 'parse_args',
                                       return_value=args), \
                        mock.patch('os.fdopen', side_effect=open_output), \
                        mock.patch('json.dump', side_effect=dump):
                    with self.assertRaises(OSError) as caught:
                        jsonpatch_cli.patch_files()
                self.assertIs(caught.exception, failure)
                self.assertTrue(opened[0].closed)
                self.assertEqual(self.read(doc), {'a': 1})
                self.assertEqual(sorted(os.listdir(self.dir)), ['doc.json', 'patch.json'])

    def test_jsonpatch_in_place_cleans_temp_on_fdopen_error(self):
        for backup in (False, True):
            with self.subTest(backup=backup):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                self.dir = tmp.name
                doc = self.write('doc.json', {'a': 1})
                patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
                parser = jsonpatch_cli.jsonpatch_parser
                args = parser.parse_args(['-i', doc, patch] + (['-b'] if backup else []))
                self.addCleanup(args.ORIGINAL.close)
                self.addCleanup(args.PATCH.close)
                descriptors = []

                def close_if_open(fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

                def fail_fdopen(fd, *args, **kwargs):
                    descriptors.append(fd)
                    self.addCleanup(close_if_open, fd)
                    raise OSError('cannot wrap temporary descriptor')

                with mock.patch.object(parser, 'parse_args', return_value=args), \
                        mock.patch('os.fdopen', side_effect=fail_fdopen):
                    jsonpatch_cli.patch_files()

                self.assertEqual(self.read(doc), {'a': 2})
                if backup:
                    self.assertEqual(self.read(doc + '.orig'), {'a': 1})
                with self.assertRaises(OSError):
                    os.fstat(descriptors[0])
                expected = ['doc.json', 'patch.json']
                if backup:
                    expected.append('doc.json.orig')
                self.assertEqual(sorted(os.listdir(self.dir)), sorted(expected))

    def test_jsonpatch_in_place_preserves_original_on_replace_error(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args(['-i', doc, patch])
        self.addCleanup(args.ORIGINAL.close)
        self.addCleanup(args.PATCH.close)

        with mock.patch.object(parser, 'parse_args', return_value=args), \
                mock.patch('os.rename', side_effect=PermissionError('cannot replace')), \
                mock.patch('os.replace', side_effect=PermissionError('cannot replace')):
            with self.assertRaises(PermissionError):
                jsonpatch_cli.patch_files()

        self.assertTrue(os.path.exists(doc))
        self.assertEqual(self.read(doc), {'a': 1})
        self.assertEqual(sorted(os.listdir(self.dir)), ['doc.json', 'patch.json'])

    def test_jsonpatch_in_place_preserves_original_on_chmod_error(self):
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args(['-i', doc, patch])
        self.addCleanup(args.ORIGINAL.close)
        self.addCleanup(args.PATCH.close)

        with mock.patch.object(parser, 'parse_args', return_value=args), \
                mock.patch('os.chmod', side_effect=PermissionError('cannot chmod')):
            with self.assertRaises(PermissionError):
                jsonpatch_cli.patch_files()

        self.assertEqual(self.read(doc), {'a': 1})
        self.assertEqual(sorted(os.listdir(self.dir)), ['doc.json', 'patch.json'])

    def test_jsonpatch_in_place_existing_backup(self):
        # an older backup is replaced, also when the backup is repeated
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        backup = self.write('doc.json.orig', {'previous': True})
        res = self.run_script('jsonpatch', '-i', '-b', doc, patch)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read(doc), {'a': 2})
        self.assertEqual(self.read(backup), {'a': 1})

        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 3}])
        res = self.run_script('jsonpatch', '-i', '-b', doc, patch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read(doc), {'a': 3})
        self.assertEqual(self.read(backup), {'a': 2})
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ['doc.json', 'doc.json.orig', 'patch.json'])

    def test_jsonpatch_in_place_existing_backup_without_temporary_file(self):
        # the fallback that writes ORIGINAL directly replaces it as well
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        backup = self.write('doc.json.orig', {'previous': True})
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args(['-i', '-b', doc, patch])
        self.addCleanup(args.ORIGINAL.close)
        self.addCleanup(args.PATCH.close)

        with mock.patch.object(parser, 'parse_args', return_value=args), \
                mock.patch('tempfile.mkstemp', side_effect=OSError('read-only')):
            jsonpatch_cli.patch_files()

        self.assertEqual(self.read(doc), {'a': 2})
        self.assertEqual(self.read(backup), {'a': 1})
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ['doc.json', 'doc.json.orig', 'patch.json'])

    @unittest.skipUnless(hasattr(os, 'link'), 'needs hard links')
    def test_jsonpatch_in_place_backup_that_links_to_original(self):
        # left behind if an earlier run failed after linking the backup;
        # replacing a link to a file by another one does nothing
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        os.link(doc, doc + '.orig')
        res = self.run_script('jsonpatch', '-i', '-b', doc, patch)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read(doc), {'a': 2})
        self.assertEqual(self.read(doc + '.orig'), {'a': 1})
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ['doc.json', 'doc.json.orig', 'patch.json'])

    def test_jsonpatch_in_place_keeps_backup_on_backup_error(self):
        # neither the original nor an older backup is lost
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'replace', 'path': '/a', 'value': 2}])
        backup = self.write('doc.json.orig', {'previous': True})
        parser = jsonpatch_cli.jsonpatch_parser
        args = parser.parse_args(['-i', '-b', doc, patch])
        self.addCleanup(args.ORIGINAL.close)
        self.addCleanup(args.PATCH.close)

        with mock.patch.object(parser, 'parse_args', return_value=args), \
                mock.patch('os.replace', side_effect=PermissionError('cannot replace')):
            with self.assertRaises(PermissionError):
                jsonpatch_cli.patch_files()

        self.assertEqual(self.read(doc), {'a': 1})
        self.assertEqual(self.read(backup), {'previous': True})
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ['doc.json', 'doc.json.orig', 'patch.json'])

    def test_jsonpatch_in_place_failing_patch(self):
        # the patch is applied before the file is replaced, so it is kept
        doc = self.write('doc.json', {'a': 1})
        patch = self.write('patch.json', [{'op': 'remove', 'path': '/b'}])
        res = self.run_script('jsonpatch', '-i', '-b', doc, patch)
        self.assert_error(res, 'jsonpatch', "can't remove a non-existent object 'b'")
        self.assertEqual(self.read(doc), {'a': 1})
        self.assertEqual(sorted(os.listdir(self.dir)), ['doc.json', 'patch.json'])

    def test_version(self):
        for script in ['jsondiff', 'jsonpatch']:
            with self.subTest(script=script):
                res = self.run_script(script, '--version')
                self.assertEqual(res.stdout, '{0} {1}\n'.format(script, jsonpatch.__version__))


class PathNotFoundTests(unittest.TestCase):
    """ JsonPatchPathNotFound is raised for locations that don't exist """

    def assertNotFound(self, doc, operation):
        with self.assertRaises(jsonpatch.JsonPatchPathNotFound) as cm:
            jsonpatch.apply_patch(doc, [operation])
        self.assertIsInstance(cm.exception, jsonpatch.JsonPatchConflict)
        self.assertEqual(cm.exception.op.operation, operation)

    def assertOtherConflict(self, doc, operation):
        with self.assertRaises(jsonpatch.JsonPatchConflict) as cm:
            jsonpatch.apply_patch(doc, [operation])
        self.assertNotIsInstance(cm.exception, jsonpatch.JsonPatchPathNotFound)

    def test_is_conflict(self):
        self.assertTrue(issubclass(jsonpatch.JsonPatchPathNotFound,
                                   jsonpatch.JsonPatchConflict))

    def test_remove_missing_member(self):
        self.assertNotFound({'data': {}},
                            {'op': 'remove', 'path': '/data/another'})

    def test_remove_missing_element(self):
        self.assertNotFound({'a': [1]}, {'op': 'remove', 'path': '/a/1'})

    def test_replace_missing_member(self):
        self.assertNotFound({'a': {}},
                            {'op': 'replace', 'path': '/a/b', 'value': 1})

    def test_replace_missing_element(self):
        self.assertNotFound({'a': [1]},
                            {'op': 'replace', 'path': '/a/1', 'value': 1})

    def test_move_missing_from(self):
        self.assertNotFound({'a': {}},
                            {'op': 'move', 'from': '/a/b', 'path': '/c'})
        self.assertNotFound({'a': []},
                            {'op': 'move', 'from': '/a/0', 'path': '/c'})

    def test_copy_missing_from(self):
        self.assertNotFound({'a': {}},
                            {'op': 'copy', 'from': '/a/b', 'path': '/c'})
        self.assertNotFound({'a': []},
                            {'op': 'copy', 'from': '/a/0', 'path': '/c'})

    def test_other_conflicts(self):
        self.assertOtherConflict({}, {'op': 'remove', 'path': ''})
        self.assertOtherConflict({'a': []},
                                 {'op': 'add', 'path': '/a/5', 'value': 1})
        self.assertOtherConflict({'a': (1, 2)},
                                 {'op': 'remove', 'path': '/a/0'})
        self.assertOtherConflict({'a': {}},
                                 {'op': 'move', 'from': '/a', 'path': '/a/b'})

    def test_idempotent_remove_subclass(self):
        """ The recipe from the tutorial """
        class IdempotentRemoveOperation(jsonpatch.RemoveOperation):
            def apply(self, obj):
                try:
                    return super().apply(obj)
                except jsonpatch.JsonPatchPathNotFound:
                    return obj

        class IdempotentJsonPatch(jsonpatch.JsonPatch):
            operations = MappingProxyType(dict(
                jsonpatch.JsonPatch.operations,
                remove=IdempotentRemoveOperation,
            ))

        patch = IdempotentJsonPatch([
            {'op': 'remove', 'path': '/data/another'},
            {'op': 'remove', 'path': '/list/3'},
            {'op': 'add', 'path': '/x', 'value': 1},
        ])
        doc = {'data': {}, 'list': [1]}
        self.assertEqual(patch.apply(doc),
                         {'data': {}, 'list': [1], 'x': 1})
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            IdempotentJsonPatch([{'op': 'remove', 'path': ''}]).apply(doc)


class DocumentationTests(ScriptRunner, unittest.TestCase):
    """ The code examples in the documentation run and give the shown output """

    doc_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'doc')

    def doc_path(self, name):
        path = os.path.join(self.doc_dir, name)
        if not os.path.exists(path):
            self.skipTest('documentation not available')
        return path

    def test_tutorial(self):
        path = self.doc_path('tutorial.rst')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            failed, attempted = doctest.testfile(
                path, module_relative=False, optionflags=doctest.ELLIPSIS)
        self.assertGreater(attempted, 0)
        self.assertEqual(failed, 0, out.getvalue())

    def shell_sessions(self, path):
        """ Yield (command, expected output) for each "$ " line of the
        shell examples in ``.. code-block:: bash`` blocks """
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
        in_block = False
        command, output = None, []
        for line in lines + ['']:
            if line.startswith('.. code-block:: bash'):
                in_block = True
                continue
            if in_block and line and not line[0].isspace():
                in_block = False
            text = line.strip()
            if command is not None and (not in_block or not text or
                                        text.startswith(('$ ', '#'))):
                yield command, output
                command, output = None, []
            if not in_block:
                continue
            if text.startswith('$ '):
                command = text[2:]
            elif command is not None:
                # keep indentation relative to the code block
                output.append(line[4:])

    def test_commandline(self):
        path = self.doc_path('commandline.rst')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sessions = list(self.shell_sessions(path))
        self.assertGreater(len(sessions), 0)

        for command, output in sessions:
            with self.subTest(command=command):
                args = shlex.split(command)
                expected = ''.join(line + '\n' for line in output)
                program, args = args[0], args[1:]

                if program == 'cat':
                    # "cat" introduces the input files of the examples
                    filename = os.path.join(tmp.name, args[0])
                    if not os.path.exists(filename):
                        with open(filename, 'w', encoding='utf-8') as f:
                            f.write(expected)
                    with open(filename, encoding='utf-8') as f:
                        self.assertEqual(f.read(), expected)
                    continue

                self.assertIn(program, ['jsondiff', 'jsonpatch'])
                redirect = None
                if '>' in args:
                    redirect = args[args.index('>') + 1]
                    args = args[:args.index('>')]

                res = self.run_script(program, *args, cwd=tmp.name)
                self.assertEqual(res.stderr, "")

                if redirect:
                    with open(os.path.join(tmp.name, redirect), 'w',
                              encoding='utf-8') as f:
                        f.write(res.stdout)
                    res.stdout = ''
                self.assertEqual(res.stdout, expected)


class AppendOperationTests(unittest.TestCase):

    def test_appends_at_existing_string_locations(self):
        cases = [
            ({'message': 'Hello'}, '/message', ' World', {'message': 'Hello World'}),
            ({'a': {'b': ''}}, '/a/b', '\ud55c\uae00', {'a': {'b': '\ud55c\uae00'}}),
            (['Hello'], '/0', '!', ['Hello!']),
            ({'a/b~c': 'Hello'}, '/a~1b~0c', '!', {'a/b~c': 'Hello!'}),
            ({'message': 'Hello'}, '/message', '', {'message': 'Hello'}),
            ({'-': 'a'}, '/-', 'b', {'-': 'ab'}),
        ]
        for doc, path, value, expected in cases:
            with self.subTest(path=path, value=value):
                original = copy.deepcopy(doc)
                operations = [{'op': 'append', 'path': path, 'value': value}]
                patch = jsonpatch.JsonPatchWithAppend(operations)
                self.assertEqual(patch.apply(doc), expected)
                self.assertEqual(doc, original)
                self.assertEqual(patch.apply(doc, in_place=True), expected)
                self.assertEqual(operations, [{'op': 'append', 'path': path, 'value': value}])

    def test_rejects_non_string_values_and_targets(self):
        for value in (None, 1, True, [], {}, b'bytes'):
            with self.subTest(value=value):
                patch = jsonpatch.JsonPatchWithAppend([
                    {'op': 'append', 'path': '/message', 'value': value},
                ])
                with self.assertRaises(jsonpatch.JsonPatchConflict) as raised:
                    patch.apply({'message': 'Hello'})
                self.assertIsInstance(raised.exception.op, jsonpatch.AppendOperation)
        for target in (None, 1, True, [], {}, b'bytes'):
            with self.subTest(target=target):
                patch = jsonpatch.JsonPatchWithAppend([
                    {'op': 'append', 'path': '/message', 'value': '!'},
                ])
                with self.assertRaises(jsonpatch.JsonPatchConflict):
                    patch.apply({'message': target})

    def test_reports_missing_value(self):
        patch = jsonpatch.JsonPatchWithAppend([{'op': 'append', 'path': '/message'}])
        with self.assertRaises(jsonpatch.InvalidJsonPatch) as raised:
            patch.apply({'message': 'Hello'})
        self.assertIsInstance(raised.exception.op, jsonpatch.AppendOperation)

    def test_rejects_root_append(self):
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '', 'value': '!'},
        ])
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            patch.apply('Hello')

    def test_reports_missing_paths(self):
        for doc, path in (({}, '/missing'), ({}, '/missing/child'),
                          (['a'], '/1'), (['a'], '/-1'), (['a'], '/-')):
            with self.subTest(path=path):
                patch = jsonpatch.JsonPatchWithAppend([
                    {'op': 'append', 'path': path, 'value': '!'},
                ])
                with self.assertRaises(jsonpatch.JsonPatchPathNotFound) as raised:
                    patch.apply(doc)
                self.assertIsInstance(raised.exception.op, jsonpatch.AppendOperation)

    def test_rejects_immutable_container(self):
        # a tuple can be indexed like an array, but not be modified
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '/foo/0', 'value': '!'},
        ])
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            patch.apply({'foo': ('Hello',)})


class AppendInterfaceTests(unittest.TestCase):

    def test_preserves_standard_operations(self):
        operations = [
            {'op': 'replace', 'path': '/message', 'value': 'Hello', 'v': 'ignored'},
            {'op': 'append', 'path': '/message', 'value': '!'},
            {'op': 'test', 'path': '/message', 'value': 'Hello!'},
        ]
        self.assertEqual(jsonpatch.JsonPatchWithAppend(operations).apply({'message': ''}),
                         {'message': 'Hello!'})
        with self.assertRaises(jsonpatch.InvalidJsonPatch):
            jsonpatch.JsonPatch([{'op': 'append', 'path': '/message', 'value': '!'}])

    def test_rejects_nonstandard_notation(self):
        first = {'op': 'append', 'path': '/message', 'value': 'Hello'}
        for operations in ([{'o': 'append', 'p': '/message', 'v': '!'}],
                           [first, {'v': '!'}], [first, {'value': '!'}]):
            with self.subTest(operations=operations):
                with self.assertRaises(jsonpatch.InvalidJsonPatch):
                    jsonpatch.JsonPatchWithAppend(operations)

    def test_inherited_serialization_and_generator_reuse(self):
        operations = [{'op': 'append', 'path': '/message', 'value': '!'}]
        patch = jsonpatch.JsonPatchWithAppend(op for op in operations)
        restored = jsonpatch.JsonPatchWithAppend.from_string(patch.to_string())
        self.assertEqual(list(patch), operations)
        self.assertEqual(json.loads(patch.to_string()), operations)
        self.assertEqual(patch, restored)
        self.assertEqual(hash(patch), hash(restored))
        for _ in range(2):
            self.assertEqual(patch.apply({'message': 'Hello'}), {'message': 'Hello!'})

    def test_custom_loader_pointer_and_subclass(self):
        calls = []

        def loads(text):
            calls.append(text)
            return json.loads(text)

        class CustomPatch(jsonpatch.JsonPatchWithAppend):
            json_loader = staticmethod(loads)

        text = '[{"op":"append","path":"/message","value":"!"}]'
        for kwargs in ({}, {'loads': loads}):
            patch = CustomPatch.from_string(text, pointer_cls=CustomJsonPointer, **kwargs)
            self.assertIsInstance(patch, CustomPatch)
            self.assertIsInstance(patch._ops[0].pointer, CustomJsonPointer)
            self.assertEqual(patch.apply({'message': 'Hello'}), {'message': 'Hello!'})
        self.assertEqual(calls, [text, text])


class AppendAtomicTests(unittest.TestCase):

    def test_atomic_failure_restores_mixed_operations(self):
        for doc, path in (({'message': 'Hello'}, '/message'), (['Hello'], '/0')):
            for failure in ({'op': 'test', 'path': path, 'value': 'wrong'},
                            {'op': 'remove', 'path': '/99' if isinstance(doc, list) else '/missing'}):
                with self.subTest(doc=doc, failure=failure):
                    original = copy.deepcopy(doc)
                    patch = jsonpatch.JsonPatchWithAppend([
                        {'op': 'append', 'path': path, 'value': '!'}, failure,
                    ])
                    with self.assertRaises(jsonpatch.JsonPatchException) as raised:
                        patch.apply(doc, in_place=True, atomic=True)
                    self.assertEqual(doc, original)
                    self.assertEqual(raised.exception.op.operation, failure)

    def test_atomic_failure_restores_nested_containers_in_place(self):
        # The rollback undoes the append in the container it changed, so
        # references to nested arrays and objects stay valid
        doc = {'messages': [{'text': 'Hello'}], 'count': 1}
        messages = doc['messages']
        message = messages[0]
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '/messages/0/text', 'value': '!'},
            {'op': 'test', 'path': '/count', 'value': 2},
        ])
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, {'messages': [{'text': 'Hello'}], 'count': 1})
        self.assertIs(doc['messages'], messages)
        self.assertIs(messages[0], message)
        self.assertEqual(message, {'text': 'Hello'})

    def test_atomic_apply_does_not_copy_the_document(self):
        doc = {'message': 'Hello'}
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '/message', 'value': '!'},
        ])
        with mock.patch.object(jsonpatch.copy, 'deepcopy', side_effect=AssertionError):
            self.assertIs(patch.apply(doc, in_place=True, atomic=True), doc)
        self.assertEqual(doc, {'message': 'Hello!'})

    def test_atomic_subclass_with_own_apply_copies_the_document(self):
        # Its changes don't go through the journal, so they are undone by
        # restoring a copy
        class LoudAppend(jsonpatch.AppendOperation):
            def _apply(self, obj, journal):
                obj['log'] = 'appended'
                return super()._apply(obj, journal)

        class LoudPatch(jsonpatch.JsonPatchWithAppend):
            operations = dict(jsonpatch.JsonPatchWithAppend.operations,
                              append=LoudAppend)

        doc = {'message': 'Hello'}
        patch = LoudPatch([
            {'op': 'append', 'path': '/message', 'value': '!'},
            {'op': 'test', 'path': '/message', 'value': 'wrong'},
        ])
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, {'message': 'Hello'})

    def test_non_atomic_failure_keeps_previous_changes(self):
        doc = {'message': 'Hello'}
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '/message', 'value': '!'},
            {'op': 'test', 'path': '/message', 'value': 'wrong'},
        ])
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            patch.apply(doc, in_place=True)
        self.assertEqual(doc, {'message': 'Hello!'})

    def test_atomic_success_and_append_failure(self):
        doc = {'message': 'Hello'}
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'append', 'path': '/message', 'value': '!'},
        ])
        self.assertIs(patch.apply(doc, in_place=True, atomic=True), doc)
        self.assertEqual(doc, {'message': 'Hello!'})
        patch = jsonpatch.JsonPatchWithAppend([
            {'op': 'replace', 'path': '/message', 'value': 1},
            {'op': 'append', 'path': '/message', 'value': '!'},
        ])
        with self.assertRaises(jsonpatch.JsonPatchConflict):
            patch.apply(doc, in_place=True, atomic=True)
        self.assertEqual(doc, {'message': 'Hello!'})


class AppendDiffTests(unittest.TestCase):

    def test_generates_only_the_string_suffix(self):
        for optimization in (True, False):
            patch = jsonpatch.JsonPatchWithAppend.from_diff(
                {'message': 'Hello'}, {'message': 'Hello World'}, optimization=optimization)
            self.assertEqual(patch.patch, [
                {'op': 'append', 'path': '/message', 'value': ' World'},
            ])
            self.assertEqual(patch.apply({'message': 'Hello'}), {'message': 'Hello World'})

    def test_preserves_root_array_and_non_append_changes(self):
        cases = [
            ('Hello', 'Hello World', [{'op': 'replace', 'path': '', 'value': 'Hello World'}]),
            (['Hello'], ['Hello World'], [{'op': 'replace', 'path': '/0', 'value': 'Hello World'}]),
            ({'m': 'Hello'}, {'m': 'Hello'}, []),
            ({'m': 'Hello'}, {'m': 'He'}, [{'op': 'replace', 'path': '/m', 'value': 'He'}]),
            ({'m': 'Hello'}, {'m': 'Hallo'}, [{'op': 'replace', 'path': '/m', 'value': 'Hallo'}]),
            ({'m': 'Hello'}, {'m': 1}, [{'op': 'replace', 'path': '/m', 'value': 1}]),
            ({}, {'m': 'Hello'}, [{'op': 'add', 'path': '/m', 'value': 'Hello'}]),
        ]
        for src, dst, expected in cases:
            with self.subTest(src=src, dst=dst):
                patch = jsonpatch.JsonPatchWithAppend.from_diff(src, dst)
                self.assertEqual(patch.patch, expected)
                self.assertEqual(patch.apply(src), dst)

    def test_nested_and_escaped_locations(self):
        for src, dst, path in (
                ({'a/b~c': ''}, {'a/b~c': '\ud55c\uae00'}, '/a~1b~0c'),
                ([{'message': 'Hello'}], [{'message': 'Hello!'}], '/0/message'),
                ({'a': {'m': 'Hello'}}, {'a': {'m': 'Hello!'}}, '/a/m')):
            with self.subTest(path=path):
                patch = jsonpatch.JsonPatchWithAppend.from_diff(src, dst)
                self.assertEqual(patch.patch[0]['op'], 'append')
                self.assertEqual(patch.patch[0]['path'], path)
                self.assertEqual(patch.apply(src), dst)

    def test_generated_tests_guard_the_original_text(self):
        patch = jsonpatch.JsonPatchWithAppend.from_diff(
            {'m': 'Hello'}, {'m': 'Hello!'}, generate_test_ops=True)
        self.assertEqual(patch.patch, [
            {'op': 'test', 'path': '/m', 'value': 'Hello'},
            {'op': 'append', 'path': '/m', 'value': '!'},
        ])
        self.assertEqual(patch.apply({'m': 'Hello'}), {'m': 'Hello!'})
        with self.assertRaises(jsonpatch.JsonPatchTestFailed):
            patch.apply({'m': 'Other'})

    def test_preserves_options_subclasses_and_copied_values(self):
        calls = []

        def dumps(value):
            calls.append(value)
            return json.dumps(value)

        class CustomPatch(jsonpatch.JsonPatchWithAppend):
            json_dumper = staticmethod(dumps)

        for kwargs in ({}, {'dumps': dumps}):
            for optimization in (True, False):
                src = {'m': 'Hello', 'old': 1}
                dst = {'m': 'Hello!', 'new': 1, 'items': [2]}
                patch = CustomPatch.from_diff(src, dst, optimization=optimization,
                                              pointer_cls=CustomJsonPointer, **kwargs)
                self.assertIsInstance(patch, CustomPatch)
                self.assertEqual(patch.apply(src), dst)
                self.assertEqual(any(op['op'] == 'move' for op in patch), optimization)
                self.assertTrue(all(isinstance(op.pointer, CustomJsonPointer) for op in patch._ops))
                dst['items'].append(3)
                self.assertEqual(patch.apply(src)['items'], [2])
        self.assertTrue(calls)


class StandardAppendIsolationTests(unittest.TestCase):

    def test_standard_entrypoints_reject_append(self):
        operations = [{'op': 'append', 'path': '/message', 'value': ' World'}]
        for create in (lambda: jsonpatch.JsonPatch(operations),
                       lambda: jsonpatch.JsonPatch.from_string(json.dumps(operations)),
                       lambda: jsonpatch.apply_patch({'message': 'Hello'}, operations)):
            with self.assertRaises(jsonpatch.InvalidJsonPatch):
                create()

    def test_standard_diff_replaces_strings(self):
        patch = jsonpatch.make_patch({'message': 'Hello'}, {'message': 'Hello World'})
        self.assertEqual(patch.patch, [
            {'op': 'replace', 'path': '/message', 'value': 'Hello World'},
        ])

    def test_additional_members_are_not_aliases(self):
        operations = [{'op': 'replace', 'path': '/message',
                       'value': 'canonical', 'v': 'ignored'}]
        self.assertEqual(jsonpatch.JsonPatch(operations).apply({'message': 'Hello'}),
                         {'message': 'canonical'})


def load_tests(loader, tests, pattern):
    """ Adds the doctests of jsonpatch to the tests of this module """
    tests.addTests(doctest.DocTestSuite(jsonpatch))
    return tests


if __name__ == '__main__':
    unittest.main()
