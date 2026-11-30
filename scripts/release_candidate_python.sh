# Shared by Build and Deploy; the checkout is owned by the hosted runner.
# Matching numeric UID/GID avoids Git's dubious-ownership check without
# globally trusting repositories. -i is required for the catalog JSON pipe.
candidate_python() {
  docker run --rm -i --network none \
    --user "$(id -u):$(id -g)" --env HOME=/tmp --env PYTHONDONTWRITEBYTECODE=1 \
    --mount type=bind,src="$GITHUB_WORKSPACE",dst=/workspace,readonly \
    --workdir /workspace --entrypoint python "$IMAGE_REF" "$@"
}
