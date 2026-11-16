Fix Formatter.render(value, prefix): a changed prefix must invalidate the relevant cached value. Identical value/prefix pairs reuse a result and do not increment calls again.
