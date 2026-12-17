#include "llama.h"
#include "ggml-rpc.h"
#include "ggml-cpu.h"
#include "nlohmann/json.hpp"
#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstdio>
#include <fstream>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>
using json = nlohmann::json;
using Clock = std::chrono::steady_clock;
static double ms(Clock::time_point a) { return std::chrono::duration<double, std::milli>(Clock::now()-a).count(); }
static void require(bool ok, const char * why) { if (!ok) throw std::runtime_error(why); }
// Wall-clock seconds, for the SC_T markers on stderr: a harness lines them up with its own sampled
// counters (the F49 counting proxy's history, the coordinator's heartbeats), which use the same clock.
static double epoch() { return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count(); }

// Backend sampling (speed experiment E3) keeps the logits row on the device holding the output layer only if
// nothing asks for it on the host. The pinned greedy backend sampler sets the sampled token but leaves the
// logits view it was given as an output, so llama_context still copies the whole F32 row back every token
// (llama-graph.cpp, build_sampling; llama-context.cpp, copy_tensor_async_rows), and the token comes back in
// a fetch of its own on top. Measured on loopback: the same 0.61 MB a token on the last link, and one more
// round trip. Placed after greedy in the chain, this stateless sampler drops that output, so only the 4-byte
// token is fetched. On the CPU path it does nothing.
static const char * sc_drop_logits_name(const llama_sampler *) { return "sc-drop-logits"; }
static void sc_drop_logits_apply(llama_sampler *, llama_token_data_array *) {}
static llama_sampler * sc_drop_logits_clone(const llama_sampler *);
static bool sc_drop_logits_backend_init(llama_sampler *, ggml_backend_buffer_type_t, uint32_t) { return true; }
static void sc_drop_logits_backend_apply(llama_sampler *, ggml_context *, ggml_cgraph *, llama_sampler_data * data) {
    data->logits = nullptr;
}
static void sc_drop_logits_copy_state(const llama_sampler *, llama_sampler *) {}
static llama_sampler_i sc_drop_logits_i = {
    /* .name              = */ sc_drop_logits_name,
    /* .accept            = */ nullptr,
    /* .apply             = */ sc_drop_logits_apply,
    /* .reset             = */ nullptr,
    /* .clone             = */ sc_drop_logits_clone,
    /* .free              = */ nullptr,
    /* .backend_init      = */ sc_drop_logits_backend_init,
    /* .backend_accept    = */ nullptr,
    /* .backend_apply     = */ sc_drop_logits_backend_apply,
    /* .backend_set_input = */ nullptr,
    /* .backend_reset     = */ nullptr,
    /* .copy_state        = */ sc_drop_logits_copy_state,
};
static llama_sampler * sc_drop_logits_clone(const llama_sampler *) { return llama_sampler_init(&sc_drop_logits_i, nullptr); }

int main(int argc, char ** argv) {
    if (argc == 2 && std::string(argv[1]) == "--version") { puts(SC_REVISION); return 0; }
    // Separate from --version, whose output the coordinator compares exactly against the pinned
    // revision. The probe produces both the baseline and the split tokens, so the mixed-build gate
    // has to be able to ask it which commit it came from.
    if (argc == 2 && std::string(argv[1]) == "--build") { puts(SC_BUILD_COMMIT); return 0; }
    try {
        require(argc == 2, "usage: sc-split-probe CONFIG.json");
        std::ifstream in(argv[1]); json cfg; in >> cfg;
        auto endpoints = cfg.value("endpoints", std::vector<std::string>{});
        auto shares = cfg.value("shares", std::vector<float>{});
        int limit = cfg.value("tokens", 24);
        require(limit >= 1 && limit <= 128, "tokens must be 1..128");
        require(endpoints.size() <= 3 && endpoints.size() == shares.size(), "endpoint/share mismatch");
        require(std::set<std::string>(endpoints.begin(), endpoints.end()).size() == endpoints.size(), "duplicate endpoint");
        llama_log_set([](ggml_log_level, const char * text, void *) { fputs(text, stderr); }, nullptr);
        llama_backend_init();
        std::vector<ggml_backend_dev_t> devices;
        for (size_t i = 0; i < endpoints.size(); ++i) {
            require(endpoints[i].rfind("127.0.0.1:", 0) == 0 && shares[i] > 0, "RPC must use loopback tunnel and positive share");
            auto reg = ggml_backend_rpc_add_server(endpoints[i].c_str());
            require(reg && ggml_backend_reg_dev_count(reg) == 1, "worker must expose exactly one CPU");
            devices.push_back(ggml_backend_reg_dev_get(reg, 0));
            fprintf(stderr, "SC_DEVICE %zu %s\n", i, ggml_backend_dev_name(devices.back()));
        }
        devices.push_back(nullptr);
        // Load the endpoints' weights at the same time (llama-parallel-load.patch). An SC_PARALLEL_LOAD already
        // set in the environment wins, so a run can be pinned either way; the config key is the default.
        if (!getenv("SC_PARALLEL_LOAD")) {
            const char * mode = cfg.value("parallel_load", true) ? "1" : "0";
#ifdef _WIN32
            _putenv_s("SC_PARALLEL_LOAD", mode);
#else
            setenv("SC_PARALLEL_LOAD", mode, 0);
#endif
        }
        auto params = llama_model_default_params();
        params.n_gpu_layers = endpoints.empty() ? 0 : 999;
        params.split_mode = LLAMA_SPLIT_MODE_LAYER;
        params.devices = devices.data();
        params.tensor_split = shares.empty() ? nullptr : shares.data();
        params.use_extra_bufts = false;
        auto start = Clock::now();
        auto model = llama_model_load_from_file(cfg.at("model").get<std::string>().c_str(), params);
        require(model != nullptr, "model load failed");
        auto vocab = llama_model_get_vocab(model);
        auto prompt = cfg.at("prompt").get<std::string>();
        std::vector<llama_token> input(prompt.size() + 32);
        int n = llama_tokenize(vocab, prompt.data(), (int)prompt.size(), input.data(), (int)input.size(), true, true);
        require(n > 0 && n <= 256, "prompt must contain 1..256 tokens"); input.resize(n);
        auto ctx_params = llama_context_default_params();
        ctx_params.n_ctx = 512; ctx_params.n_batch = 256; ctx_params.n_ubatch = 64;
        ctx_params.n_threads = 2; ctx_params.n_threads_batch = 2;
        // Opt-in (speed experiment E3): sample greedily inside the compute graph on the device holding the
        // output layer, so the 0.6 MB F32 logits row stays off the last link. The chain must outlive the
        // context, and the same chain is the CPU sampler below, which returns the backend's token when
        // there is one. EXPERIMENTAL in the pinned llama.cpp; token equality is the gate, not the speed.
        bool backend_sampling = getenv("SC_BACKEND_SAMPLING") ? getenv("SC_BACKEND_SAMPLING")[0] == '1' : cfg.value("backend_sampling", false);
        llama_sampler * chain = llama_sampler_chain_init(llama_sampler_chain_default_params());
        llama_sampler_chain_add(chain, llama_sampler_init_greedy());
        // SC_KEEP_LOGITS=1 reproduces the pinned behaviour (logits still returned) as the experiment's control.
        bool keep_logits = getenv("SC_KEEP_LOGITS") && getenv("SC_KEEP_LOGITS")[0] == '1';
        if (backend_sampling && !keep_logits) llama_sampler_chain_add(chain, llama_sampler_init(&sc_drop_logits_i, nullptr));
        llama_sampler_seq_config seq_sampler{0, chain};
        if (backend_sampling) { ctx_params.samplers = &seq_sampler; ctx_params.n_samplers = 1; }
        auto ctx = llama_init_from_model(model, ctx_params); require(ctx != nullptr, "context creation failed");
        fprintf(stderr, "SC_T prefill_start %.3f\n", epoch());
        auto prefill = Clock::now();
        require(llama_decode(ctx, llama_batch_get_one(input.data(), n)) == 0, "prefill decode failed");
        double prefill_ms = ms(prefill);
        fprintf(stderr, "SC_T prefill_end %.3f\n", epoch());
        auto decode = Clock::now();
        auto sampler = chain;
        std::vector<llama_token> output; std::string text;
        // Per generated token, the wall time from one token being available to the next: llama_decode
        // returns before the graph has run (the scheduler is asynchronous), and the wait lands in the
        // sampling call that reads the result, so only the two together are a token's cost. SC_T dec_start
        // and dec_end bracket the same interval, in wall-clock seconds, for harnesses on this host.
        std::vector<double> token_ms;
        auto ready = Clock::now(); // reset before each decode below
        for (int i = 0; i < limit; ++i) {
            auto token = llama_sampler_sample(sampler, ctx, -1);
            if (i > 0) {
                token_ms.push_back(ms(ready));
                fprintf(stderr, "SC_T dec_end %d %.3f\n", i - 1, epoch());
            }
            if (llama_vocab_is_eog(vocab, token)) break;
            output.push_back(token);
            std::vector<char> piece(256);
            int count = llama_token_to_piece(vocab, token, piece.data(), (int)piece.size(), 0, true);
            if (count < 0) { piece.resize(-count); count = llama_token_to_piece(vocab, token, piece.data(), (int)piece.size(), 0, true); }
            require(count >= 0, "token conversion failed"); text.append(piece.data(), count);
            if (i+1 < limit) {
                ready = Clock::now();
                fprintf(stderr, "SC_T dec_start %d %.3f\n", i, epoch());
                require(llama_decode(ctx, llama_batch_get_one(&token, 1)) == 0, "generation decode failed");
            }
        }
        require(!output.empty(), "empty generation");
        double decode_ms = ms(decode);
        llama_free(ctx); llama_sampler_free(sampler); llama_model_free(model); llama_backend_free();
        json result = {{"ok",true},{"token_ids",output},{"text",text},{"prompt_tokens",n},
                       {"backend_sampling",backend_sampling},{"backend_logits_returned",backend_sampling && keep_logits},{"prefill_ms",prefill_ms},{"decode_ms",decode_ms},{"wall_ms",ms(start)},
                       {"token_ms",token_ms}};
        printf("SC_RESULT %s\n", result.dump(-1, ' ', false, json::error_handler_t::replace).c_str());
        return 0;
    } catch (const std::exception & e) { fprintf(stderr, "SC_FAILURE %s\n", e.what()); return 1; }
}
