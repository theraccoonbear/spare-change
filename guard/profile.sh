# Sourced by login and interactive shells: put the gh/git guard wrappers first
# on PATH. Calling /usr/bin/gh or /usr/bin/git directly bypasses them; the
# GH_TOKEN scope is the real limit.
case ":${PATH}:" in
    *:/opt/spare-change/bin:*) ;;
    *) PATH="/opt/spare-change/bin:${PATH}" ;;
esac
export PATH
