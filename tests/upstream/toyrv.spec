# a package of the root, upstream in version 1, and ours in an older one, 0.5, which recommends toyrvweak, which
# toyrvtool conflicts with
Name: toyrv
Version: %{toyver}
Release: 1
Summary: A package of the root of the tests, which ours, recommending toyrvweak, replaces
License: MIT
BuildArch: noarch
%if "%{toyver}" == "0.5"
Recommends: toyrvweak
%endif

%description
%{summary}.

%files
