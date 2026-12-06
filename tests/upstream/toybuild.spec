# a package of ours whose build root test_resolve.py resolves, by case: rec, repl, cap, weak or obs
Name: toybuild-%{case}
Version: 1
Release: 1
Summary: A package of the tests, built on the root of toyrec, toyrepl and toyrv
License: MIT
%if "%{case}" == "rec"
BuildRequires: toytool
%endif
%if "%{case}" == "repl"
BuildRequires: toyuser
%endif
%if "%{case}" == "cap"
BuildRequires: toycap
%endif
%if "%{case}" == "weak"
BuildRequires: toyrvtool
%endif
%if "%{case}" == "obs"
BuildRequires: toyobs
%endif

%description
%{summary}.
