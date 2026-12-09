# the packages of the build roots test_resolve.py resolves on the root of toyrec, toyrepl and toyrv
Name: toyroots
Version: 1
Release: 1
Summary: The packages of the build roots of the tests
License: MIT
BuildArch: noarch

%description
%{summary}.

# in the root, installed without its weak dependency
%package -n toyrec
Summary: A package of the root, recommending toyweak
Recommends: toyweak

%description -n toyrec
%{summary}.

%package -n toyweak
Summary: The weak dependency of toyrec

%description -n toyweak
%{summary}.

%package -n toytool
Summary: A tool needing toyrec
Requires: toyrec

%description -n toytool
%{summary}.

%package -n toyuser
Summary: A tool needing toyrepl, which ours replaces
Requires: toyrepl

%description -n toyuser
%{summary}.

# the providers of toycap: only toycapb can be installed with toyrec, or with toyobs of ours, which replaces it
%package -n toycapa
Summary: A provider of toycap, conflicting with toyrec and toyobs
Provides: toycap
Conflicts: toyrec
Conflicts: toyobs

%description -n toycapa
%{summary}.

%package -n toycapb
Summary: A provider of toycap
Provides: toycap

%description -n toycapb
%{summary}.

# what distro-sync of ours of toyrv installs, conflicting with toyrvtool, of the same source package, which a build
# needs after: the build's repository has toyrvweak only when the lock pins it
%package -n toyrvweak
Summary: The weak dependency of ours of toyrv

%description -n toyrvweak
%{summary}.

%package -n toyrvtool
Summary: A tool conflicting with toyrvweak
Conflicts: toyrvweak

%description -n toyrvtool
%{summary}.

%files -n toyrvweak
%files -n toyrvtool
%files -n toyrec
%files -n toyweak
%files -n toytool
%files -n toyuser
%files -n toycapa
%files -n toycapb
