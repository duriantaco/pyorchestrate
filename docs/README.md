# Maintain the documentation site

Edit [guide.md](guide.md) for the written guide and [site.html](site.html) for the page layout. Rebuild `index.html` after editing either file.

```sh
python3 -m pip install markdown-it-py
python3 docs/build.py
python3 docs/build.py --check
```

Open `docs/index.html` locally or serve `docs/` with a static server. The video, captions, and images are in `docs/assets/`.

To publish on GitHub Pages, choose **Deploy from a branch** in the repository's Pages settings, then select the branch containing the site and its **/docs** folder. The checked-in HTML and `.nojekyll` let GitHub Pages serve the site directly. [GitHub Pages publishing](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)
