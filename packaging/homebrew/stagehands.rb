# Homebrew formula template for a tap repository (e.g. duriantaco/homebrew-tap).
# Users install with:
#   brew tap duriantaco/tap
#   brew install stagehands
#
# Before publishing to a tap, update `url`, `sha256`, and the PyYAML resource block
# (or generate them via `brew update-python-resources`).

class Stagehands < Formula
  include Language::Python::Virtualenv

  desc "Manage coding agents across Git repositories with exact native conversation bindings"
  homepage "https://github.com/duriantaco/stagehands"
  url "https://github.com/duriantaco/stagehands/archive/refs/tags/v0.2.0.tar.gz"
  sha256 "REPLACE_WITH_RELEASE_TARBALL_SHA256"
  license "MIT"
  head "https://github.com/duriantaco/stagehands.git", branch: "main"

  depends_on "python@3.13"
  depends_on "tmux"

  resource "PyYAML" do
    url "https://files.pythonhosted.org/packages/source/p/pyyaml/pyyaml-6.0.3.tar.gz"
    sha256 "d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f"
  end

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/stagehands --version")
  end
end
