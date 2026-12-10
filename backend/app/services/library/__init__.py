"""The team analysis library: analyses people put in a downloaded report are kept as reusable recipes (never data), so
others working on the same program can add them to their own session. See models.py for what is stored.

  keys       pure functions: keys, signature, hashes
  store      the only module that knows where rows live (DynamoDB or local files)
  names      how a user id is shown as a name
  publisher  turns the analyses of a downloaded report into rows
  fit        whether a recipe can run on a session's data
  catalog    the list a session sees (dedupe, fit, grouping)
  importer   copies a recipe into a session
"""
