# a package of ours replacing toyrec, of the root, by another name: in the repository of ours, as dnf installs the
# packages obsoleting those it is asked for
Name: toyobs
Version: 1
Release: 1
Summary: A package obsoleting toyrec
License: MIT
BuildArch: noarch
Obsoletes: toyrec

%description
%{summary}.

%files
