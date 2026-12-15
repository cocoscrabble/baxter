"""Baxter's views, one module per area; ``base`` holds what they share.

Import a view from its module (``tournaments.views.pairings``): this
package re-exports nothing, so each name has one home and a
``mock.patch`` target is always the real one.
"""
