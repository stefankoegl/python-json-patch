Commandline Utilities
=====================

The JSON patch package contains the commandline utilities ``jsondiff`` and
``jsonpatch``.

Both utilities read JSON files as UTF-8. When ``jsonpatch`` modifies a file
in-place, it also writes UTF-8.

If a file cannot be read or written, is not valid JSON, or if the patch
cannot be applied, both print a one-line error message to standard error and
exit with status 2. ``jsondiff`` exits with status 1 if the files differ,
like ``diff``, and with 0 if they are equal.

``jsondiff``
------------

The program ``jsondiff`` can be used to create a JSON patch by comparing two
JSON files ::

    usage: jsondiff [-h] [--indent INDENT] [-u] [-t] [-v] FILE1 FILE2

    Diff two JSON files

    positional arguments:
      FILE1
      FILE2

    options:
      -h, --help            show this help message and exit
      --indent INDENT       Indent output by n spaces
      -u, --preserve-unicode
                            Output Unicode character as-is without using Code
                            Point
      -t, --test-ops        Precede each remove and replace operation by a test of
                            the value it changes
      -v, --version         show program's version number and exit

Example
^^^^^^^

.. code-block:: bash

    # inspect JSON files
    $ cat a.json
    { "a": [1, 2], "b": 0 }

    $ cat b.json
    { "a": [1, 2, 3], "c": 100 }

    # show patch in "dense" representation
    $ jsondiff a.json b.json
    [{"op": "remove", "path": "/b"}, {"op": "add", "path": "/c", "value": 100}, {"op": "add", "path": "/a/2", "value": 3}]

    # show patch with some indentation
    $ jsondiff a.json b.json --indent=2
    [
      {
        "op": "remove",
        "path": "/b"
      },
      {
        "op": "add",
        "path": "/c",
        "value": 100
      },
      {
        "op": "add",
        "path": "/a/2",
        "value": 3
      }
    ]



``jsonpatch``
-------------

The program ``jsonpatch`` applies a JSON patch to a JSON document.

Use ``-`` for ``ORIGINAL`` to read the document from standard input, and
supply a patch filename in that case. If ``ORIGINAL`` is a file, omit
``PATCH`` or pass ``-`` to read the patch from standard input.
``--in-place`` requires ``ORIGINAL`` to be a file. If it is a symbolic link,
the file it points to is modified, and ``--backup`` creates the backup next to
that file.

::

    usage: jsonpatch [-h] [--indent INDENT] [-b] [-i] [-v] [-u] ORIGINAL [PATCH]

    Apply a JSON patch on a JSON file

    positional arguments:
      ORIGINAL              Original file
      PATCH                 Patch file (read from stdin if omitted)

    options:
      -h, --help            show this help message and exit
      --indent INDENT       Indent output by n spaces
      -b, --backup          Back up ORIGINAL if modifying in-place
      -i, --in-place        Modify ORIGINAL in-place instead of to stdout
      -v, --version         show program's version number and exit
      -u, --preserve-unicode
                            Output Unicode character as-is without using Code
                            Point

Example
^^^^^^^

.. code-block:: bash

    # create a patch
    $ jsondiff a.json b.json > patch.json

    # show the result after applying a patch
    $ jsonpatch a.json patch.json
    {"a": [1, 2, 3], "c": 100}

    $ jsonpatch a.json patch.json --indent=2
    {
      "a": [
        1,
        2,
        3
      ],
      "c": 100
    }

    # pipe result into new file
    $ jsonpatch a.json patch.json --indent=2 > c.json

    # c.json now equals b.json, so there is no difference to print
    $ jsondiff b.json c.json

