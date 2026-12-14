# Build the upstream packages of the tests into /out/repo/<arch>/, from the specs in /specs, with their versions and
# architectures: toyarch 2 is for x86_64 only, and the repositories of x86_64 have toymulti for i686 too.
dnf -q -y install rpm-build createrepo_c
toy() { rpmbuild -bb --define "_topdir /tmp/rpmbuild" --define "_rpmdir /out" --define "toyver $1" "${@:2}"; }
toy 1 /specs/toyrun.spec && toy 2 /specs/toyrun.spec
toy 1 /specs/toylib.spec && toy 2 /specs/toylib.spec
toy 1 /specs/toypc.spec
# the source packages of the toys, published for toyrun 1 only, like a version whose source is not published yet
rpmbuild -bs --define "_topdir /tmp/rpmbuild" --define "_srcrpmdir /out/repo/Source" --define "toyver 1" /specs/toyrun.spec
createrepo_c -q /out/repo/Source
toy 1 --target x86_64 /specs/toyarch.spec && toy 2 --target x86_64 /specs/toyarch.spec
toy 1 --target aarch64 /specs/toyarch.spec
for target in x86_64 i686 aarch64; do
    toy 1 --target $target /specs/toymulti.spec
done
# the build roots of test_resolve.py: their packages, ours of toyrepl, toyrv and toyobs, in their own repository, and the
# source packages of the builds, in builds/
toy 1 /specs/toyroots.spec && toy 1 /specs/toyrepl.spec && toy 1 /specs/toyrv.spec
toy 0.5 --define "_rpmdir /out/repo/ours" /specs/toyrepl.spec
toy 0.5 --define "_rpmdir /out/repo/ours" /specs/toyrv.spec
rpmbuild -bb --define "_topdir /tmp/rpmbuild" --define "_rpmdir /out/repo/ours" /specs/toyobs.spec
createrepo_c -q /out/repo/ours
for case in rec repl cap weak obs; do
    rpmbuild -bs --define "_topdir /tmp/rpmbuild" --define "_srcrpmdir /out/repo/builds" --define "case $case" \
        /specs/toybuild.spec
done
for arch in x86_64_v2 x86_64 aarch64; do
    mkdir -p /out/repo/$arch
    cp /out/noarch/* /out/"${arch%_v2}"/* /out/repo/$arch
    if [ "${arch%_v2}" = x86_64 ]; then
        cp /out/i686/* /out/repo/$arch
    fi
    createrepo_c -q /out/repo/$arch
done
