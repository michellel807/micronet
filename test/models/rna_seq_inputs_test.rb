require "test_helper"

class RnaSeqInputsTest < ActiveSupport::TestCase
  COUNTS = "gene_id\ta1\ta2\tb1\tb2\tb3\ng1\t10\t0\t5\t7\t3\ng2\t1\t2\t3\t4\t5\n".freeze
  METADATA = "sample\tcondition\tbatch\na1\tctrl\tx\na2\tctrl\ty\nb1\ttrt\tx\nb2\ttrt\ty\nb3\ttrt\tx\n".freeze

  setup { @directory = Pathname.new(Dir.mktmpdir) }
  teardown { FileUtils.rm_rf(@directory) }

  def inputs(counts: COUNTS, metadata: METADATA, counts_name: "counts.tsv", metadata_name: "metadata.tsv",
             annotations: nil, annotations_name: "annotations.tsv")
    counts_path = @directory.join(counts_name)
    metadata_path = @directory.join(metadata_name)
    File.write(counts_path, counts)
    File.write(metadata_path, metadata)
    annotations_path = annotations && @directory.join(annotations_name).tap { |path| File.write(path, annotations) }
    RnaSeq::Inputs.new(counts_path, metadata_path, annotations_path)
  end

  def assert_invalid(pattern, **files)
    error = assert_raises(RnaSeq::Inputs::Invalid) { inputs(**files) }
    assert_match pattern, error.message
  end

  test "reads samples, condition columns and replicate counts" do
    result = inputs
    assert_equal %w[a1 a2 b1 b2 b3], result.sample_ids
    assert_equal %w[condition batch], result.condition_columns
    assert_equal({ "ctrl" => 2, "trt" => 3 }, result.levels("condition"))
    assert_equal({ "x" => 3, "y" => 2 }, result.levels("batch"))
    assert_equal({}, result.levels("sample"))
  end

  test "finds columns that vary within another column's values" do
    examples = Rails.root.join("lib/examplefiles/rnaseq")
    time_course = RnaSeq::Inputs.new(examples.join("timecourse_counts.tsv"), examples.join("timecourse_sample_metadata.tsv"))
    assert time_course.varies_within?("condition", "time"), "control and treated share each time point"
    assert time_course.varies_within?("time", "condition")
    assert_not time_course.varies_within?("time", "time")
    assert_not time_course.varies_within?("sample", "time"), "only sample sheet columns other than sample are compared"
    assert_equal({ "condition" => ["time"], "time" => ["condition"] }, time_course.columns_varying_within)

    # Each batch here holds one condition only, so condition does not vary within batch.
    one_per_batch = "sample\tcondition\tbatch\na1\tctrl\tx\na2\tctrl\tx\nb1\ttrt\ty\nb2\ttrt\ty\n"
    counts = "gene_id\ta1\ta2\tb1\tb2\ng1\t10\t0\t5\t7\n"
    assert_not inputs(counts: counts, metadata: one_per_batch).varies_within?("condition", "batch")
  end

  test "counts the genes that pass the low-count prefilter among chosen samples" do
    counts = "gene_id\ta1\ta2\tb1\tb2\tb3\ng1\t10\t0\t5\t7\t3\ng2\t10\t12\t0\t0\t0\ng3\t0\t0\t10\t11\t0\n\ng4\t9\t9\t9\t9\t9\n"
    result = inputs(counts: counts)
    assert_equal 2, result.genes_passing_prefilter(%w[a1 a2 b1 b2 b3], 2), "g2 and g3; g4 is just under 10 reads"
    assert_equal 3, result.genes_passing_prefilter(%w[a1 a2 b1 b2 b3], 1)
    assert_equal 1, result.genes_passing_prefilter(%w[b1 b2 b3], 2), "only the chosen samples count"
    assert_equal 0, result.genes_passing_prefilter(%w[a1 a2 b1 b2 b3], 2, min_count: 13)

    r_style = "\"a1\",\"a2\",\"b1\",\"b2\"\n\"g1\",10,10,0,0\n\"g2\",0,0,0,10\n"
    metadata = "sample,condition\na1,ctrl\na2,ctrl\nb1,trt\nb2,trt\n"
    csv = inputs(counts: r_style, metadata: metadata, counts_name: "counts.csv", metadata_name: "metadata.csv")
    assert_equal 1, csv.genes_passing_prefilter(%w[a1 a2 b1 b2], 2)
  end

  test "the example files are accepted" do
    examples = Rails.root.join("lib/examplefiles/rnaseq")
    result = RnaSeq::Inputs.new(examples.join("counts.tsv"), examples.join("sample_metadata.tsv"))
    assert_equal({ "control" => 4, "treated" => 4 }, result.levels("condition"))
  end

  test "csv files, quoted fields and R-style headers without a gene column are accepted" do
    counts = "\"a1\",\"a2\",\"b1\",\"b2\"\n\"g1\",1,2,3,4\n"
    metadata = "sample,condition\na1,ctrl\na2,ctrl\nb1,trt\nb2,trt\n"
    result = inputs(counts: counts, metadata: metadata, counts_name: "counts.csv", metadata_name: "metadata.csv")
    assert_equal %w[a1 a2 b1 b2], result.sample_ids
  end

  test "sample names must match between the files" do
    metadata = METADATA.sub("b3\ttrt\tx\n", "c9\ttrt\tx\n")
    assert_invalid(/sample sheet but not the count matrix: "c9".*columns not in the sample sheet are: "gene_id", "b3"/, metadata: metadata)
  end

  FISSION_COUNTS = <<~TSV.freeze
    chromosome\tstart\tend\tstrand\tpombase_id\tsymbol\tbiotype\ta1\ta2\tb1\tb2\tb3
    I\t1\t5662\t-\tSPAC212.11\ttlh1\tprotein_coding\t10\t0\t5\t7\t3
    I\t7619\t9274\t+\tSPAC212.09c\tSPAC212.09c\tpseudogene\t1\t2\t3\t4\t5
    I\t11027\t11556\t+\tSPNCRNA.70\tdup\tncRNA\t9\t9\t9\t9\t9
    II\t12000\t13000\t+\tSPBC1.01\tdup\tprotein_coding\t0\t1\t0\t1\t0
  TSV

  test "columns the sample sheet does not list are gene information, and several need a chosen gene ID column" do
    result = inputs(counts: FISSION_COUNTS)
    assert_equal %w[a1 a2 b1 b2 b3], result.sample_ids
    assert_equal %w[chromosome start end strand pombase_id symbol biotype], result.info_columns, "start and end are numbers but not samples"
    assert result.gene_id_column_needed?
    assert result.canonical_rewrite_needed?

    summaries = result.info_column_summaries.index_by { |column| column["name"] }
    assert_equal({ "name" => "pombase_id", "examples" => %w[SPAC212.11 SPAC212.09c SPNCRNA.70], "distinct" => 4, "rows" => 4,
                   "blank" => 0, "unique" => true }, summaries["pombase_id"])
    assert_equal [2, false], summaries["chromosome"].values_at("distinct", "unique")
    assert_equal [3, false], summaries["symbol"].values_at("distinct", "unique")
    assert summaries["start"]["unique"], "a unique numeric column can still be chosen"
  end

  test "a chosen gene ID column is checked and the counts are rewritten as gene_id and samples" do
    counts_path = @directory.join("counts.tsv")
    metadata_path = @directory.join("metadata.tsv")
    File.write(counts_path, FISSION_COUNTS)
    File.write(metadata_path, METADATA)

    chosen = RnaSeq::Inputs.new(counts_path, metadata_path, gene_id_column: "pombase_id")
    assert_not chosen.gene_id_column_needed?
    assert_equal %w[chromosome start end strand symbol biotype], chosen.ignored_columns
    canonical = @directory.join("canonical.tsv")
    chosen.write_canonical_counts(canonical)
    assert_equal "gene_id\ta1\ta2\tb1\tb2\tb3\nSPAC212.11\t10\t0\t5\t7\t3\n", canonical.read.lines.first(2).join
    rewritten = RnaSeq::Inputs.new(canonical, metadata_path)
    assert_equal "gene_id", rewritten.gene_id_column
    assert_not rewritten.canonical_rewrite_needed?
    assert_equal 4, rewritten.genes_passing_prefilter(%w[a1 a2 b1 b2 b3], 0)

    error = assert_raises(RnaSeq::Inputs::Invalid) { RnaSeq::Inputs.new(counts_path, metadata_path, gene_id_column: "symbol") }
    assert_match(/"symbol" cannot be the gene IDs.*values repeat, for example "dup"/, error.message)
    error = assert_raises(RnaSeq::Inputs::Invalid) { RnaSeq::Inputs.new(counts_path, metadata_path, gene_id_column: "a1") }
    assert_match(/no column named "a1" besides the samples/, error.message)
  end

  test "annotations are matched against the chosen gene ID column only" do
    annotations = "gene_id\tterm\nSPAC212.11\tA\n"
    assert_nil inputs(counts: FISSION_COUNTS, annotations: annotations).annotation_summary, "not checked before the choice"
    counts_path = @directory.join("counts.tsv")
    result = RnaSeq::Inputs.new(counts_path, @directory.join("metadata.tsv"), @directory.join("annotations.tsv"), gene_id_column: "pombase_id")
    assert_equal 1, result.annotation_summary["genes_matched"]
  end

  test "count columns left out of the sample sheet are ignored and the prefilter counts only chosen samples" do
    metadata = "sample\tcondition\na1\tctrl\na2\tctrl\nb1\ttrt\nb2\ttrt\n"
    result = inputs(metadata: metadata)
    assert_equal %w[a1 a2 b1 b2], result.sample_ids
    assert_equal %w[gene_id b3], result.info_columns
    assert result.gene_id_column_needed?
    assert_equal 1, RnaSeq::Inputs.new(@directory.join("counts.tsv"), @directory.join("metadata.tsv"), gene_id_column: "gene_id")
                                  .genes_passing_prefilter(%w[a1 a2 b1 b2], 1), "only g1 has 10 reads in a sample"
  end

  test "one gene ID column needs no choice or rewrite" do
    result = inputs
    assert_equal "gene_id", result.gene_id_column
    assert_not result.gene_id_column_needed?
    assert_not result.canonical_rewrite_needed?
    assert_empty result.ignored_columns
  end

  test "counts must be raw whole numbers" do
    assert_invalid(/raw, non-negative whole-number counts.*"2.5"/, counts: COUNTS.sub("\t2\t", "\t2.5\t"))
    assert_invalid(/"-1"/, counts: COUNTS.sub("\t0\t", "\t-1\t"))
  end

  test "rows must have as many columns as the header" do
    assert_invalid(/Row 3 of the count matrix has 5 columns/, counts: COUNTS.sub("\t5\n", "\n"))
  end

  test "the sample sheet needs a sample column and a condition column" do
    assert_invalid(/column named "sample"/, metadata: METADATA.sub("sample\t", "name\t"))
    assert_invalid(/at least one column besides "sample"/, metadata: "sample\na1\na2\nb1\nb2\nb3\n")
  end

  test "duplicates, blanks and too few samples are rejected" do
    assert_invalid(/duplicate sample columns: "a1"/, counts: COUNTS.sub("\ta2\t", "\ta1\t"))
    assert_invalid(/more than once: "a1"/, metadata: METADATA.sub("a2\tctrl", "a1\tctrl"))
    assert_invalid(/empty value for sample "a2"/, metadata: METADATA.sub("a2\tctrl\ty", "a2\t\ty"))
    assert_invalid(/at least 4 sample columns/, counts: "gene_id\ta1\ta2\ng1\t1\t2\n", metadata: "sample\tcondition\na1\tctrl\na2\ttrt\n")
  end

  test "empty and missing files are reported" do
    assert_invalid(/count matrix is empty/, counts: "")
    assert_invalid(/header row but no genes/, counts: "gene_id\ta1\ta2\tb1\tb2\n")
    error = assert_raises(RnaSeq::Inputs::Invalid) { RnaSeq::Inputs.new(@directory.join("none.tsv"), @directory.join("none2.tsv")) }
    assert_match(/upload a count matrix/, error.message)
  end

  test "an optional annotation table is summarized" do
    assert_nil inputs.annotation_summary
    result = inputs(annotations: "Gene_ID\tTerm\tSource\ng1\tA;B\tKEGG\ng2\tC\t\nother\tD\tCOG\n")
    assert_equal({ "rows" => 3, "genes_matched" => 2, "genes_in_counts" => 2, "sources" => %w[KEGG annotation COG] },
                 result.annotation_summary)
    csv = inputs(annotations: "gene_id,term\ng1,A\n", annotations_name: "annotations.csv")
    assert_equal 1, csv.annotation_summary["genes_matched"]
  end

  test "the example annotation tables match the example count matrices" do
    examples = Rails.root.join("lib/examplefiles/rnaseq")
    { "counts.tsv" => ["sample_metadata.tsv", "annotations.tsv"],
      "timecourse_counts.tsv" => ["timecourse_sample_metadata.tsv", "timecourse_annotations.tsv"] }.each do |counts, (metadata, annotations)|
      summary = RnaSeq::Inputs.new(examples.join(counts), examples.join(metadata), examples.join(annotations)).annotation_summary
      assert_equal 2000, summary["genes_in_counts"]
      assert_operator summary["genes_matched"], :>, 1500
      assert_equal %w[COG KEGG], summary["sources"].sort
    end
  end

  test "annotation tables need gene_id and term columns and IDs from the count matrix" do
    assert_invalid(/needs columns named "gene_id" and "term" \(missing: term\)/, annotations: "gene_id\tpathway\ng1\tA\n")
    assert_invalid(/no rows with both a gene_id and a term/, annotations: "gene_id\tterm\ng1\t\n")
    assert_invalid(/None of the annotation table's gene IDs appear in the count matrix \(for example "G1"/,
                   annotations: "gene_id\tterm\nG1\tA\n")
    assert_invalid(/annotation table is empty/, annotations: "")
  end
end
