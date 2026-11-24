require "test_helper"

class UserMailerTest < ActionMailer::TestCase
  setup do
    @user = User.create!(email: "submission-mail@example.com")
    @job = Job.create!(user: @user, status: "Job submitted", submission_number: 812, submission_options: {
      "Analyses" => "Gaussian Process Plot",
      "Gaussian Process subset" => "Strain: <control>",
      "Gaussian Process pooling" => "None"
    })
  end

  test "submission and problem notifications identify the job and include saved choices" do
    messages = [
      UserMailer.with(job: @job).confirm_email,
      UserMailer.failedjob_email(@job, "Analysis failed"),
      UserMailer.job_cancelled_email(@job),
      UserMailer.failed_heatmap_email(@job, "Heatmap failed"),
      UserMailer.with(job: @job).admin_email
    ]

    messages.each do |message|
      assert_includes message.subject, "[Job ##{@job.submission_number}]"
      assert_includes (message.html_part || message).body.decoded, "Strain: &lt;control&gt;"
      if message.text_part
        assert_includes message.text_part.body.decoded, "Strain: <control>"
      end
    end
  end

  test "older jobs without saved choices still render" do
    @job.update!(submission_options: {})
    message = UserMailer.processedjob_email([], @job)

    assert_includes message.subject, "[Job ##{@job.submission_number}]"
    assert_includes message.text_part.body.decoded, "Attached is your final analyzed data."
  end

  test "results omit submission details and unchanged time step settings" do
    [1, 3].each do |requested|
      message = UserMailer.processedjob_email([], @job, {
        "Gaussian Process Plot" => { requested: requested, used: requested, retried: false }
      }, requested)

      assert_includes message.subject, "[Job ##{@job.submission_number}]"
      [message.html_part, message.text_part].each do |part|
        body = part.body.decoded
        assert_not_includes body, "Submission Details"
        assert_not_includes body, "Uploaded Files"
        assert_not_includes body, "Analyses To Run"
        assert_not_includes body, "time step"
        assert_not_includes body, "MicroNet Adjusted This Job"
        assert_not_includes body, "Strain:"
      end
    end
  end

  test "results explain automatic time step changes and preserve analysis warnings" do
    message = UserMailer.processedjob_email([], @job, {
      "Gaussian Process Plot" => { requested: 1, used: 11, retried: true, high_impact: true }
    }, 1, [{ analysis: "Fit Statistics", message: "Available memory exceeded", attempted_tss: [1, 3] }])

    [message.html_part, message.text_part].each do |part|
      body = Nokogiri::HTML(part.body.decoded).text
      assert_includes body, "MicroNet Adjusted This Job"
      assert_match(/Started with time step size:\s*1/, body)
      assert_match(/Completed using time step size:\s*11/, body)
      assert_includes body, "high time step size"
      assert_includes body, "Some Analyses Could Not Be Completed"
      assert_includes body, "Available memory exceeded"
      assert_not_includes body, "Submission Details"
      assert_not_includes body, "Your Time Step Setting"
    end
  end

  test "renders filenames and analyses in separate review-style sections" do
    @job.update!(submission_options: SubmissionSummary.from_session({
      chart_types: %w[gp_plot fit_stats], gp_subset_column: "condition",
      gp_conditions: ["(--Fe)"], gp_pool_by_column: "None", pool_replicates: "no",
      usr_data_file_paths: ["/private/uploads/data <1>.txt"],
      usr_mapping_file_paths: ["mapping cleaned 1.txt"],
      usr_meta_file_path: "metadata.txt", usr_interval_file_path: "interval.txt"
    }))
    message = UserMailer.with(job: @job.reload).confirm_email
    html = Nokogiri::HTML(message.html_part.body.decoded)

    assert_includes html.css("h3").map(&:text), "Uploaded Files"
    assert_includes html.css("h3").map(&:text), "Analyses To Run"
    assert_includes html.css("p").map(&:text), "Data Files: data <1>.txt"
    assert_includes html.css("p").map(&:text), "Gaussian Process Plot (Subset on condition: (--Fe); No pooling)"
    assert_includes html.css("p").map(&:text), "Fit Statistics (No pooling)"
    assert_includes message.html_part.body.decoded, "data &lt;1&gt;.txt"
    %w[metadata.txt interval.txt].each do |filename|
      assert_includes message.text_part.body.decoded, filename
    end
    assert_includes message.text_part.body.decoded, "Mapping Files: mapping cleaned 1.txt"
    assert_not_includes message.text_part.body.decoded, "/private/uploads"
  end

  test "growth subjects are unchanged and RNA-seq jobs are named in every subject" do
    assert_equal "Schmid Lab Microbial Growth Model: Job Failed [Job #812]", UserMailer.failedjob_email(@job, "x").subject

    rnaseq = Job.create!(user: @user, status: "Job submitted", analysis_type: "rnaseq",
                         submission_options: { "Comparison" => "treated vs <control> (reference)" })
    [UserMailer.with(job: rnaseq).confirm_email, UserMailer.failedjob_email(rnaseq, "x"), UserMailer.job_cancelled_email(rnaseq)].each do |message|
      assert message.subject.start_with?("Schmid Lab RNA-seq Analysis: "), message.subject
      assert_includes message.html_part.body.decoded, "treated vs &lt;control&gt; (reference)"
    end
  end

  test "RNA-seq submissions list inputs and selections as two titled blocks" do
    rnaseq = Job.create!(user: @user, status: "Job submitted", analysis_type: "rnaseq",
                         submission_options: { "Analysis" => "RNA-seq: Time course (DESeq2)", "Covariates" => "None",
                                               "Uploaded Files" => { "Count Matrix" => ["counts.tsv"], "Sample Metadata" => ["samples.tsv"] } })
    message = UserMailer.with(job: rnaseq).confirm_email
    blocks = Nokogiri::HTML(message.html_part.body.decoded).css("p").map { |paragraph| paragraph.text.squish }
    assert_includes blocks, "Inputs Count Matrix: counts.tsv Sample Metadata: samples.tsv"
    assert_includes blocks, "Selections Analysis: RNA-seq: Time course (DESeq2) Covariates: None"
    assert_includes message.text_part.body.decoded, "Inputs\nCount Matrix: counts.tsv\nSample Metadata: samples.tsv\n\nSelections\nAnalysis:"
  end

  test "RNA-seq results summarize the comparison, list attachments and explain warnings" do
    rnaseq = Job.create!(user: @user, status: "Completed", analysis_type: "rnaseq")
    manifest = {
      "design" => "~ batch + condition",
      "contrast" => { "test_level" => "treated", "reference_level" => "control" },
      "samples" => { "in_model" => 8 },
      "genes" => { "in_input" => 2000, "tested" => 1951, "significant" => 209, "significant_up" => 109, "significant_down" => 100 }
    }
    Dir.mktmpdir do |directory|
      zip = File.join(directory, "rnaseq_results_job#{rnaseq.job_number}.zip")
      File.binwrite(zip, "PK\x03\x04")
      message = UserMailer.rnaseq_results_email(rnaseq, [zip], manifest, [{ analysis: "Plots", message: "Could not draw <plots>" }])

      assert_equal "Schmid Lab RNA-seq Analysis: Processed Data [Job ##{rnaseq.job_number}]", message.subject
      assert_equal [File.basename(zip)], message.attachments.map(&:filename)
      assert_equal "PK\x03\x04".b, message.attachments.first.decoded.b
      assert_includes message.html_part.body.decoded, "Could not draw &lt;plots&gt;"
      [Nokogiri::HTML(message.html_part.body.decoded).text, message.text_part.body.decoded].each do |text|
        body = text.squish
        assert_includes body, "Your RNA-seq analysis (Job ##{rnaseq.job_number}) is complete."
        assert_includes body, "Analysis: Which genes differ between treated and control samples?"
        assert_includes body, "Genes tested: 1,951 of 2,000"
        assert_includes body, "Significant genes: 209 (109 higher and 100 lower in treated)"
        assert_includes body, "Statistical method: Wald test of the difference between treated and control (the reference)."
        assert_includes body, "Attached: #{File.basename(zip)}"
        assert_includes body, "Best, The MicroNet Team"
        assert_equal 1, body.scan("schmidlabmodel@gmail.com").length, "one sign-off, not the layout's as well"
        assert_includes body, "Plots: Could not draw <plots>"
        assert_not_includes body, "Submission Details"
        assert_not_includes body, "time step"
      end
    end
  end

  test "time-course results state the question and do not claim a direction" do
    rnaseq = Job.create!(user: @user, status: "Completed", analysis_type: "rnaseq")
    manifest = {
      "design" => "full: ~ condition + time + condition:time; reduced: ~ condition + time (likelihood ratio test)",
      "test" => "likelihood_ratio",
      "question" => "Which genes change differently over time in treated than in control (the reference)?",
      "contrast" => { "test_level" => "treated", "reference_level" => "control" },
      "time" => { "column" => "time", "levels" => %w[0 6 24] },
      "samples" => { "in_model" => 18 },
      "genes" => { "in_input" => 2000, "tested" => 1980, "significant" => 190, "significant_up" => nil, "significant_down" => nil }
    }
    message = UserMailer.rnaseq_results_email(rnaseq, [], manifest, [])
    [Nokogiri::HTML(message.html_part.body.decoded).text, message.text_part.body.decoded].each do |text|
      body = text.squish
      assert_includes body, "Analysis: Which genes change differently over time in treated samples compared with control samples?"
      assert_includes body, "Statistical method: Likelihood ratio test comparing models with and without a condition-by-time interaction."
      assert_includes body, "Significant genes: 190"
      assert_not_includes body, "higher and"
      assert_not_includes body, "Gene clusters"
      assert_not_includes body, "reliability"
    end
  end

  test "time-course results summarize the clusters and the silhouette reliability check" do
    rnaseq = Job.create!(user: @user, status: "Completed", analysis_type: "rnaseq")
    manifest = {
      "design" => "full: ~ time; reduced: ~ 1 (likelihood ratio test)", "question" => "Which genes change over time?",
      "test" => "likelihood_ratio",
      "time" => { "column" => "time", "levels" => %w[0 6 24] }, "samples" => { "in_model" => 9 },
      "genes" => { "in_input" => 2000, "tested" => 1980, "significant" => 190, "significant_up" => nil, "significant_down" => nil },
      "clustering" => { "status" => "completed", "clusters" => 4, "silhouette" => 0.4411 }
    }
    plain = UserMailer.rnaseq_results_email(rnaseq, [], manifest, []).text_part.body.decoded.squish
    assert_includes plain, "Analysis: Which genes change over time?"
    assert_includes plain, "Statistical method: Likelihood ratio test comparing a model that includes time with an intercept-only model."
    assert_includes plain, "Gene clusters: 4 (silhouette 0.44)"
    assert_not_includes plain, "reliability"

    manifest["clustering"]["silhouette_baseline"] = { "k" => 4, "actual" => 0.4411, "shuffled_mean" => 0.0328,
                                                      "difference" => 0.4082, "shuffles" => 5 }
    message = UserMailer.rnaseq_results_email(rnaseq, [], manifest, [])
    [Nokogiri::HTML(message.html_part.body.decoded).text, message.text_part.body.decoded].each do |text|
      assert_includes text.squish, "Silhouette reliability check: shuffled baseline 0.03, difference +0.41 (near 0 means no better than random)"
    end
  end

  test "Gaussian process comparison results report the clusters that differ, not gene counts" do
    rnaseq = Job.create!(user: @user, status: "Completed", analysis_type: "rnaseq")
    manifest = {
      "experiment_type" => "condition_time_gp", "test" => "none",
      "design" => "~ time (normalization only; conditions are compared by the Gaussian process test)",
      "question" => "Which gene clusters follow a different course over time in treated than in control (the reference)?",
      "contrast" => { "variable" => "condition", "test_level" => "treated", "reference_level" => "control" },
      "time" => { "column" => "time", "levels" => %w[0 6 24] }, "samples" => { "in_model" => 18 },
      "genes" => { "in_input" => 600, "passed_prefilter" => 599, "prefilter_min_samples" => 3 },
      "clustering" => { "status" => "completed", "clusters" => 6, "silhouette" => 0.22, "genes_clustered" => 300 },
      "gaussian_process" => { "status" => "completed", "test" => {
        "alpha" => 0.05, "significant_clusters" => 2, "differing_clusters" => [1, 4],
        "warnings" => ["With these replicates there are only 20 distinct ways to relabel the samples."]
      } }
    }
    message = UserMailer.rnaseq_results_email(rnaseq, [], manifest, [])
    [Nokogiri::HTML(message.html_part.body.decoded).text, message.text_part.body.decoded].each do |part|
      text = part.squish
      assert_includes text, "Analysis: Which gene clusters follow a different course over time in treated than in control (the reference)?"
      assert_includes text, "Genes clustered: 300 most variable of 599 that passed the low-count filter"
      assert_includes text, "Clusters that differ between treated and control: 2 of 6 (clusters 1 and 4), q-value below 0.05"
      assert_includes text, "Statistical method: Gaussian process comparison of gene clusters (B-GREAT)"
      assert_includes text, "Cluster difference test: With these replicates there are only 20 distinct ways"
      assert_not_includes text, "Genes tested"
      assert_not_includes text, "Significant genes"
      assert_not_includes text, "Wald"
    end

    manifest["gaussian_process"]["test"].merge!("significant_clusters" => 0, "differing_clusters" => [], "warnings" => [])
    plain = UserMailer.rnaseq_results_email(rnaseq, [], manifest, []).text_part.body.decoded.squish
    assert_includes plain, "Clusters that differ between treated and control: 0 of 6, q-value below 0.05"
    assert_not_includes plain, "Please note"
  end
end
