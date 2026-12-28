"""Bounded trusted collection of visible document and open-shadow semantic evidence."""

# One sibling per level, never an array of every child of a hostile node.
PAGE_TRAVERSAL_HELPERS = """
    const advance = (node, root, descend, openShadow = false) => {
        if (descend && openShadow && node.shadowRoot?.firstChild)
            return node.shadowRoot.firstChild;
        if (descend && node.firstChild) return node.firstChild;
        while (node && node !== root) {
            if (node.nextSibling) return node.nextSibling;
            const parent = node.parentNode;
            if (openShadow && parent?.nodeType === 11 && parent.host) {
                node = parent.host;
                if (node.firstChild) return node.firstChild;
            } else node = parent;
        }
        return null;
    };
"""

# Do not use innerText/textContent: those materialize unbounded subtrees and can
# include editable values. The two walks have independent node/text ceilings.
PAGE_TEXT_HELPERS = (
    PAGE_TRAVERSAL_HELPERS
    + """
    const collectionSelector = 'table,ul,ol,form,[role="table"],[role="grid"]'
        + ',[role="list"],[role="form"]';
    const cut = (value, limit) => {
        const part = value.slice(0, limit);
        const last = part.charCodeAt(part.length - 1);
        return last >= 0xD800 && last <= 0xDBFF ? part.slice(0, -1) : part;
    };
    const blocked = (node, includeControls = false) => {
        if (node.nodeType !== 1) return false;
        if (['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','IFRAME','OBJECT','EMBED']
            .includes(node.tagName)) return true;
        if (!includeControls && (['INPUT','TEXTAREA','SELECT'].includes(node.tagName)
            || node.matches('[role="textbox"],[role="searchbox"],'
                + '[role="combobox"],[role="spinbutton"]'))) return true;
        if (node.isContentEditable || node.hidden || node.getAttribute('aria-hidden') === 'true')
            return true;
        const style = getComputedStyle(node);
        return style.display === 'none' || style.visibility !== 'visible' || style.opacity === '0';
    };
    const composedParent = node => node.assignedSlot || node.parentElement
        || node.getRootNode()?.host || null;
    const ancestorExclusion = (node, root, remaining) => {
        let parent = node === root ? composedParent(node) : node.assignedSlot, visits = 0;
        while (parent) {
            if (visits === remaining) return {skip: true, visits, limited: true};
            visits++;
            if (blocked(parent)) return {skip: true, visits, limited: false};
            parent = composedParent(parent);
        }
        return {skip: false, visits, limited: false};
    };
    const summary = (root, limit = 512, excludeCollections = false, budget = null,
                     articleExcerpt = false, openShadow = false,
                     composedPrivacy = false) => {
        let node = root, scanned = 0, text = '', clipped = false;
        const nodeLimit = budget ? Math.min(256, budget.remaining) : 256;
        while (node && scanned < nodeLimit && text.length < limit) {
            scanned++;
            let skip = blocked(node) || (excludeCollections && node !== root
                && node.nodeType === 1 && node.matches(collectionSelector));
            if (!skip && articleExcerpt && node !== root && node.nodeType === 1) {
                // Timestamp labels remain metadata even when the link loses its href.
                // Stop at the article so a surrounding link cannot hide prose dates.
                skip = node.matches('article,[role="article"]')
                    || node.tagName === 'TIME'
                        && node.closest('a,article,[role="article"]')?.tagName === 'A';
            }
            if ((openShadow || composedPrivacy) && !skip) {
                const ancestors = ancestorExclusion(node, root, nodeLimit - scanned);
                scanned += ancestors.visits;
                skip = ancestors.skip;
                if (ancestors.limited) break;
            }
            if (!skip && node.nodeType === 3) {
                const range = document.createRange();
                range.selectNode(node);
                const box = range.getBoundingClientRect();
                if (box.width > 0 && box.height > 0) {
                    const remaining = limit - text.length;
                    const value = node.nodeValue || '';
                    const part = cut(value, remaining + 1).replace(/\\s+/g, ' ').trim();
                    const addition = (text && part ? ' ' : '') + part;
                    clipped ||= value.length > remaining || addition.length > remaining;
                    text += cut(addition, remaining);
                }
            }
            node = advance(node, root, !skip, openShadow);
        }
        if (budget) budget.remaining -= scanned;
        return {text, text_truncated: clipped || node !== null};
    };
"""
)

REGION_SCRIPT = (
    "root => {"
    + PAGE_TEXT_HELPERS
    + """
    const priority = {dialog: 0, alert: 1, status: 2, form: 3, main: 4, section: 5, heading: 6};
    root ||= document.body;
    const kindOf = node => {
        const role = node.getAttribute('role');
        if (node.tagName === 'DIALOG' || role === 'dialog' || role === 'alertdialog')
            return 'dialog';
        if (role === 'alert') return 'alert';
        if (role === 'status') return 'status';
        if (node.tagName === 'FORM' || role === 'form') return 'form';
        if (node.tagName === 'MAIN' || role === 'main') return 'main';
        if (node.tagName === 'SECTION' || role === 'region') return 'section';
        if (/^H[1-6]$/.test(node.tagName) || role === 'heading') return 'heading';
        return null;
    };
    const regions = [];
    let node = root, scanned = 0, matched = 0;
    while (node && scanned < 8192) {
        scanned++;
        let skip = blocked(node);
        if (!skip) {
            const ancestors = ancestorExclusion(node, root, 8192 - scanned);
            scanned += ancestors.visits;
            skip = ancestors.skip;
            if (ancestors.limited) break;
        }
        if (!skip && node.nodeType === 1) {
            const kind = kindOf(node);
            const box = kind ? node.getBoundingClientRect() : null;
            if (kind && (box.width > 0 && box.height > 0
                         || getComputedStyle(node).display === 'contents')) {
                matched++;
                // Read at most 32 summaries, after selecting the strongest evidence.
                regions.push({kind, node, order: scanned});
                regions.sort((a,b) => priority[a.kind] - priority[b.kind] || a.order - b.order);
                if (regions.length > 32) regions.pop();
            }
        }
        node = advance(node, root, !skip, true);
    }
    return {
        regions: regions.map(region => ({kind: region.kind,
            ...summary(region.node, 512, false, null, false, true)})),
        coverage: {version: 2, scope: 'main_document_and_open_shadow', scanned_nodes: scanned,
                   scan_limit_reached: node !== null, omitted_regions: matched - regions.length}
    };
}"""
)

# The node array stays inside the trusted runtime, never in a serialized result.
REGION_CAPTURE_SCRIPT = REGION_SCRIPT.replace(
    "regions: regions.map",
    "rootIndex: regions.findIndex(region => region.node === root), "
    "nodes: regions.map(region => region.node), regions: regions.map",
)
