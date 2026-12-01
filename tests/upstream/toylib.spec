# a library of two source packages, toylib-1 and toylib-2, the latter replacing the former
%global debug_package %{nil}
Name: toylib-%{toyver}
Version: %{toyver}
Release: 1
Summary: A package of the tests
License: MIT
BuildArch: noarch

%description
%{summary}.

%package -n toylib
Summary: The library of toylib-%{toyver}

%description -n toylib
%{summary}.

%install
mkdir -p %{buildroot}/usr/share/toylib
echo %{version} > %{buildroot}/usr/share/toylib/version

%files -n toylib
/usr/share/toylib
