# Sourced by login and interactive shells: put the gh/git wrappers first on
# PATH. Calling /usr/bin/gh directly gets no token (it lives only in the
# broker container), so it can make unauthenticated public reads at most.
case ":${PATH}:" in
    *:/opt/spare-change/bin:*) ;;
    *) PATH="/opt/spare-change/bin:${PATH}" ;;
esac
export PATH
