# Third-party notices

PyVoyant does not copy third-party source code into this repository. It depends on the
packages below, installed from PyPI at the exact versions named here, which
[pyproject.toml](pyproject.toml) pins. An install from [requirements.txt](requirements.txt)
(debugpy: [requirements-debug.txt](requirements-debug.txt)) also checks their hashes.
They are listed here because the server runs them or relies on them for what it reports.

## py-spy 0.4.4

Runs as a separate program to read thread stacks and local variables from a target's
memory ([ADR-0003](docs/adr/0003-outside-reads-py-spy-and-stdlib.md)).
<https://github.com/benfred/py-spy>

```text
The MIT License (MIT)

Copyright (c) 2018-2019 Ben Frederickson

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## debugpy 1.8.22

The debugger of the `debug` profile, installed only with that profile
(`pyvoyant[debug]`). The server runs its adapter as a child process and speaks the Debug
Adapter Protocol to it; debugpy's own code runs inside the programs it debugs.
<https://github.com/microsoft/debugpy>

debugpy bundles other components, chiefly PyDev.Debugger (Eclipse Public License 1.0);
their notices ship inside the package, in `debugpy/ThirdPartyNotices.txt`.

```text
debugpy

Copyright (c) Microsoft Corporation
All rights reserved.

MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software is furnished to do so,
subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED *AS IS*, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```
