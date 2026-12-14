# a library of a name of ours, which toypc-user requires by its pkg-config capability, that rpm generates for ours
Name: toypc
Version: %{toyver}
Release: 1
Summary: A library of the tests, which ours replaces
License: MIT
BuildArch: noarch
Provides: pkgconfig(toypc) = %{toyver}

%description
%{summary}.

%package user
Summary: A package requiring toypc by its pkg-config capability
Requires: pkgconfig(toypc)

%description user
%{summary}.

%files

%files user
