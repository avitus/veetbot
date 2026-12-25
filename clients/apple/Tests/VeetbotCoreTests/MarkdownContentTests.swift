import Foundation
import Testing

@testable import VeetbotCore

@Suite struct MarkdownContentTests {
    @Test
    func testParsesTableBetweenProseBlocksAndPreservesAlignment() {
        let blocks = MarkdownContentParser.parse(
            """
            Summary

            | Name | Value | Notes |
            | :--- | ---: | :---: |
            | Alpha | 12 | Ready |

            Done
            """
        )

        #expect(
            blocks == [
                .paragraph("Summary"),
                .table(
                    MarkdownTable(
                        headers: ["Name", "Value", "Notes"],
                        alignments: [.leading, .trailing, .center],
                        rows: [["Alpha", "12", "Ready"]]
                    )
                ),
                .paragraph("Done"),
            ]
        )
    }

    @Test
    func testNormalizesCarriageReturnLineEndingsBeforeParsingTables() {
        let expected: [MarkdownContentBlock] = [
            .table(
                MarkdownTable(
                    headers: ["Name", "Value"],
                    alignments: [.leading, .trailing],
                    rows: [["Alpha", "12"]]
                )
            )
        ]

        let crlf = "| Name | Value |\r\n| --- | ---: |\r\n| Alpha | 12 |"
        let carriageReturn = "| Name | Value |\r| --- | ---: |\r| Alpha | 12 |"

        #expect(MarkdownContentParser.parse(crlf) == expected)
        #expect(MarkdownContentParser.parse(carriageReturn) == expected)
    }

    @Test
    func testPipesInsideCodeAndEscapedPipesStayInsideCells() throws {
        let blocks = MarkdownContentParser.parse(
            """
            | Expression | Description |
            | --- | --- |
            | `left|right` | first \\| second |
            """
        )
        let block = try #require(blocks.first)
        guard case .table(let table) = block else {
            Issue.record("Expected a Markdown table")
            return
        }

        #expect(table.rows == [["`left|right`", "first \\| second"]])
    }

    @Test
    func testShortRowsArePaddedAndExtraCellsAreIgnored() throws {
        let blocks = MarkdownContentParser.parse(
            """
            A | B | C
            --- | --- | ---
            1 | 2
            3 | 4 | 5 | 6
            """
        )
        let block = try #require(blocks.first)
        guard case .table(let table) = block else {
            Issue.record("Expected a Markdown table")
            return
        }

        #expect(table.rows == [["1", "2", ""], ["3", "4", "5"]])
    }

    @Test
    func testTableCellBudgetIncludesPaddingAndIsSharedWithQuotes() throws {
        let header = Array(repeating: "Name", count: 32).joined(separator: " | ")
        let separator = Array(repeating: "---", count: 32).joined(separator: " | ")
        let shortRows = String(repeating: "\n| Value |", count: 127)
        let table = header + "\n" + separator + shortRows
        let oversizedTable = table + "\n| Last |"
        let overflow = MarkdownContentParser.parse("Before\n" + oversizedTable + "\n\nAfter")
        #expect(overflow == [.paragraph("Before"), .literalTable(oversizedTable), .paragraph("After")])

        let quotedTable = "> A | B\n> --- | ---\n> 1 | 2"
        let blocks = MarkdownContentParser.parse(table + "\n\n" + quotedTable)
        guard case .table(let parsed) = blocks.first else {
            Issue.record("Expected a table at the cell budget")
            return
        }
        #expect(parsed.rows.count == 127)
        let lastRow = try #require(parsed.rows.last)
        #expect(lastRow.count == 32)
        #expect(lastRow.last == "")
        #expect(blocks.last == .blockquote([.literalTable("A | B\n--- | ---\n1 | 2")]))
    }

    @Test
    func testTableColumnLimitAppliesEvenWithoutBodyRows() {
        let header = Array(repeating: "Name", count: 33).joined(separator: " | ")
        let separator = Array(repeating: "---", count: 33).joined(separator: " | ")
        let source = header + "\n" + separator
        #expect(MarkdownContentParser.parse(source) == [.literalTable(source)])
    }

    @Test
    func testIncompleteTablesRemainParagraphsAndFencedTablesRemainCode() {
        let incomplete = "| A | B |\n| -- | --- |"
        #expect(
            MarkdownContentParser.parse(incomplete) == [
                .paragraph("| A | B | | -- | --- |")
            ]
        )

        let fenced = """
            ```markdown
            | A | B |
            | --- | --- |
            ```
            """
        #expect(
            MarkdownContentParser.parse(fenced) == [
                .codeBlock(language: "markdown", code: "| A | B |\n| --- | --- |")
            ]
        )
    }

    @Test
    func testParsesATXAndSetextHeadings() {
        let blocks = MarkdownContentParser.parse(
            """
            # Main **heading**

            ## Second heading ##

            Setext heading
            ===

            Underlined heading
            ---
            """
        )

        #expect(
            blocks == [
                .heading(level: 1, text: "Main **heading**"),
                .heading(level: 2, text: "Second heading"),
                .heading(level: 1, text: "Setext heading"),
                .heading(level: 2, text: "Underlined heading"),
            ]
        )
    }

    @Test
    func testEveryHeadingLevelIsSemiboldNeverBold() {
        #expect((1...6).allSatisfy { markdownHeadingWeight($0) == .semibold })
    }

    @Test
    func testNestedQuotesFlattenIntoRowsTaggedWithTheirDepth() {
        let blocks = MarkdownContentParser.parse(
            """
            > Outer reply
            >> Earlier reply
            >>> Earliest reply
            > Outer again
            """
        )

        #expect(
            blocks == [
                .blockquote([
                    .paragraph("Outer reply"),
                    .blockquote([
                        .paragraph("Earlier reply"),
                        .blockquote([.paragraph("Earliest reply")]),
                    ]),
                    .paragraph("Outer again"),
                ])
            ]
        )
        guard case .blockquote(let quoted)? = blocks.first else {
            Issue.record("expected a quote")
            return
        }
        #expect(
            MarkdownQuoteRow.rows(quoted) == [
                MarkdownQuoteRow(depth: 1, block: .paragraph("Outer reply")),
                MarkdownQuoteRow(depth: 2, block: .paragraph("Earlier reply")),
                MarkdownQuoteRow(depth: 3, block: .paragraph("Earliest reply")),
                MarkdownQuoteRow(depth: 1, block: .paragraph("Outer again")),
            ]
        )
    }

    @Test
    func testQuoteDepthIsBoundedAndExcessMarkersRemainVisible() {
        let prefix = String(repeating: ">", count: 16)
        let blocks = MarkdownContentParser.parse(
            """
            \(prefix) # Deep heading
            \(prefix)>> Earlier reply
            \(prefix) > > Earliest reply
            > Outer again
            After the quote
            """
        )

        guard case .blockquote(let quoted)? = blocks.first else {
            Issue.record("expected a quote")
            return
        }
        #expect(
            MarkdownQuoteRow.rows(quoted) == [
                MarkdownQuoteRow(depth: 16, block: .heading(level: 1, text: "Deep heading")),
                MarkdownQuoteRow(depth: 16, block: .paragraph(">> Earlier reply")),
                MarkdownQuoteRow(depth: 16, block: .paragraph("> > Earliest reply")),
                MarkdownQuoteRow(depth: 1, block: .paragraph("Outer again")),
            ]
        )
        #expect(blocks.dropFirst() == [.paragraph("After the quote")])
    }

    @Test
    func testParsesBlockquotesListsAndTasks() {
        let blocks = MarkdownContentParser.parse(
            """
            > ### Quoted heading
            > Body with **bold** text.

            - Alpha
              - Nested *item*
            - [x] Complete
            1. First
            2. Second
            """
        )

        #expect(
            blocks == [
                .blockquote([
                    .heading(level: 3, text: "Quoted heading"),
                    .paragraph("Body with **bold** text."),
                ]),
                .list([
                    MarkdownListItem(
                        depth: 0,
                        marker: .bullet,
                        taskIsComplete: nil,
                        text: "Alpha"
                    ),
                    MarkdownListItem(
                        depth: 1,
                        marker: .bullet,
                        taskIsComplete: nil,
                        text: "Nested *item*"
                    ),
                    MarkdownListItem(
                        depth: 0,
                        marker: .bullet,
                        taskIsComplete: true,
                        text: "Complete"
                    ),
                    MarkdownListItem(
                        depth: 0,
                        marker: .number(1),
                        taskIsComplete: nil,
                        text: "First"
                    ),
                    MarkdownListItem(
                        depth: 0,
                        marker: .number(2),
                        taskIsComplete: nil,
                        text: "Second"
                    ),
                ]),
            ]
        )
    }

    @Test
    func testParsesFencedAndIndentedCodeAndThematicBreaks() {
        let blocks = MarkdownContentParser.parse(
            """
            ```swift
            let value = 1
            ```

            ---

                indented()
            """
        )

        #expect(
            blocks == [
                .codeBlock(language: "swift", code: "let value = 1"),
                .thematicBreak,
                .codeBlock(language: nil, code: "indented()"),
            ]
        )
    }

    @Test
    func testEveryRenderedCodeBlockOffersAnAccessibleExactCopyAction() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent(
                "Veetbot/Views/MarkdownContentView.swift"
            ),
            encoding: .utf8
        )
        let codeBlockStart = try #require(
            source.range(of: "private struct MarkdownCodeBlockView: View")
        )
        let tableStart = try #require(
            source.range(
                of: "private struct MarkdownTableView: View",
                range: codeBlockStart.upperBound..<source.endIndex
            )
        )
        let codeBlockSource = source[codeBlockStart.lowerBound..<tableStart.lowerBound]

        #expect(codeBlockSource.contains("SystemClipboard.copy(code)"))
        #expect(codeBlockSource.contains("Text(language ?? \"Code\")"))
        #expect(codeBlockSource.contains("Label(\"Copy\", systemImage: \"doc.on.doc\")"))
        #expect(codeBlockSource.contains("UIPasteboard.general.string = text"))
        #expect(
            codeBlockSource.contains(
                "NSPasteboard.general.setString(text, forType: .string)"
            )
        )
        #expect(
            codeBlockSource.contains(
                ".accessibilityIdentifier(\"markdown.code.copy\")"
            )
        )
    }

    @Test
    func testParagraphsFoldSoftWrapsAndPreserveExplicitLineBreaks() {
        let blocks = MarkdownContentParser.parse(
            "soft\nwrap\n\nfirst  \nsecond\nthird\\\nfourth"
        )

        #expect(
            blocks == [
                .paragraph("soft wrap"),
                .paragraph("first\nsecond third\nfourth"),
            ]
        )
    }
}
