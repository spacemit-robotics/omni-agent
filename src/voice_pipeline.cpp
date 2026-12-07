/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "voice_pipeline.hpp"
#include "speech_split.hpp"

#include <chrono>
#include <deque>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "text_buffer.hpp"
#include "tool_speech.hpp"
#include "voice_common.hpp"

#ifdef USE_MCP
#include <nlohmann/json.hpp>

#include "mcp_helper.hpp"
using json = nlohmann::json;

namespace {

struct PendingToolCall {
    std::string id;
    std::string name;
    json args;
};

void trimConversationHistory(std::vector<spacemit_llm::ChatMessage>* messages) {
    constexpr size_t kMaxNonSystemMessages = 24;

    size_t non_system_count = 0;
    for (const auto& msg : *messages) {
        if (msg.role != spacemit_llm::ChatMessage::Role::SYSTEM) {
            non_system_count++;
        }
    }
    if (non_system_count <= kMaxNonSystemMessages) return;

    std::vector<spacemit_llm::ChatMessage> system_messages;
    std::vector<spacemit_llm::ChatMessage> non_system_messages;
    system_messages.reserve(messages->size());
    non_system_messages.reserve(non_system_count);

    for (const auto& msg : *messages) {
        if (msg.role == spacemit_llm::ChatMessage::Role::SYSTEM) {
            system_messages.push_back(msg);
        } else {
            non_system_messages.push_back(msg);
        }
    }

    size_t start = non_system_messages.size() - kMaxNonSystemMessages;
    while (start < non_system_messages.size() &&
            non_system_messages[start].role == spacemit_llm::ChatMessage::Role::TOOL) {
        start++;
    }

    std::vector<spacemit_llm::ChatMessage> trimmed = std::move(system_messages);
    trimmed.insert(trimmed.end(), non_system_messages.begin() + start, non_system_messages.end());
    messages->swap(trimmed);
}

bool collectValidToolCalls(const std::string& tool_calls_json,
        std::vector<PendingToolCall>* pending_calls,
        json* valid_tool_calls) {
    auto tool_calls = json::parse(tool_calls_json);
    *valid_tool_calls = json::array();

    for (const auto& tc : tool_calls) {
        std::string tc_id = tc.value("id", "");
        if (tc_id.empty()) {
            tc_id = "call_" + std::to_string(pending_calls->size());
        }

        if (!tc.contains("function") || !tc["function"].is_object()) {
            std::cerr << getTimestamp() << " [MCP] 跳过非法工具调用: 缺少 function\n";
            continue;
        }

        const auto& fn = tc["function"];
        if (!fn.contains("name") || !fn["name"].is_string() ||
                !fn.contains("arguments")) {
            std::cerr << getTimestamp() << " [MCP] 跳过非法工具调用: 字段不完整\n";
            continue;
        }

        std::string tool_name = fn["name"].get<std::string>();
        json tool_args;
        const json& raw_args = fn["arguments"];
        if (raw_args.is_string()) {
            try {
                tool_args = json::parse(raw_args.get<std::string>());
            } catch (const std::exception& e) {
                std::cerr << getTimestamp() << " [MCP] 跳过非法工具调用参数: "
                    << tool_name << " (" << e.what() << ")\n";
                continue;
            }
        } else {
            tool_args = raw_args;
        }

        if (!tool_args.is_object()) {
            std::cerr << getTimestamp() << " [MCP] 跳过非法工具调用参数: "
                << tool_name << " 参数不是 JSON object\n";
            continue;
        }

        valid_tool_calls->push_back({
            {"id", tc_id},
            {"type", tc.value("type", "function")},
            {"function", {
                {"name", tool_name},
                {"arguments", tool_args.dump()}
            }}
        });
        pending_calls->push_back({tc_id, tool_name, tool_args});
    }

    return !pending_calls->empty();
}

}  // namespace
#endif

namespace {

void resetVadState(VoicePipelineContext& ctx) {
    std::lock_guard<std::mutex> lock(*ctx.vad_state_mutex);
    ctx.vad_frame_buffer->clear();
    ctx.vad->Reset();
}

void resetInputState(VoicePipelineContext& ctx) {
    {
        std::lock_guard<std::mutex> lock(*ctx.buffer_mutex);
        ctx.audio_buffer->clear();
        ctx.pre_buffer->clear();
        *ctx.silence_frames = 0;
        *ctx.is_speaking = false;
    }
    *ctx.barge_in_recording = false;
    resetVadState(ctx);
}

// 等播放结束并清理收音状态，结束本轮（g_processing = false）。返回本轮是否被打断。
bool finishTurn(VoicePipelineContext& ctx) {
    while (ctx.is_playing() && g_running && !g_barge_in) {
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }

    bool interrupted = g_barge_in;
    if (!interrupted) {
        resetInputState(ctx);
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        // A wake during the wait owns the audio that follows it: flushing now would
        // drop the start of the user's command.
        interrupted = g_barge_in;
    }
    if (!interrupted) {
        if (ctx.flush_pending_capture) {
            ctx.flush_pending_capture();
        }
        resetInputState(ctx);
        std::cout << getTimestamp() << " [TTS] 播放完成，缓冲区已清理\n";
    } else {
        std::cout << getTimestamp() << " [TTS] Barge-in 打断，保留音频缓冲区\n";
        g_barge_in = false;
    }

    g_processing = false;
    std::cout << getTimestamp() << " [等待语音输入...]\n" << std::flush;
    return interrupted;
}

}  // namespace

const char* turnStatusName(TurnStatus status) {
    switch (status) {
    case TurnStatus::kCompleted:
        return "completed";
    case TurnStatus::kInterrupted:
        return "interrupted";
    case TurnStatus::kFailed:
        return "failed";
    }
    return "failed";
}

void playStartupGreeting(VoicePipelineContext& ctx, const std::string& greeting) {
    if (greeting.empty() || !g_running) return;

    g_processing = true;
    g_barge_in = false;

    std::cout << getTimestamp() << " [启动问候]: " << greeting << "\n";
    auto result = ctx.tts->Call(greeting);
    if (result && result->IsSuccess() && g_running) {
        std::cout << getTimestamp() << " [TTS] 启动问候 "
            << result->GetDurationMs() << "ms, "
            << "RTF=" << std::fixed << std::setprecision(3)
            << result->GetRTF() << "\n";
        auto audio_bytes = result->GetAudioData();
        if (!audio_bytes.empty()) {
            if (ctx.save_tts_audio) {
                ctx.save_tts_audio(audio_bytes);
            }
            auto float_samples = pcm16BytesToFloat(audio_bytes);
            ctx.enqueue_playback(float_samples, ctx.tts_sample_rate);

            auto wait_start = std::chrono::steady_clock::now();
            while (g_running && !ctx.is_playing() &&
                    std::chrono::steady_clock::now() - wait_start <
                        std::chrono::milliseconds(500)) {
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
            }
            while (g_running && ctx.is_playing()) {
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
        }
    } else {
        std::cerr << getTimestamp() << " [TTS] 启动问候合成失败\n";
    }

    resetInputState(ctx);
    std::this_thread::sleep_for(std::chrono::milliseconds(100));

    g_barge_in = false;
    g_processing = false;
}

TurnStatus processText(VoicePipelineContext& ctx, const std::string& text) {
    if (text.empty()) return TurnStatus::kCompleted;

    g_processing = true;
    g_barge_in = false;

    std::cout << "\n" << getTimestamp() << " [你]: " << text << "\n";

    TextBuffer text_buffer;
    std::string full_response;
    int sentence_count = 0;
    int total_duration_ms = 0;
    int total_processing_ms = 0;

    auto synthesizeSentence = [&](const std::string& sentence) {
        if (sentence.empty() || g_barge_in || !g_running) return;

        sentence_count++;
        auto result = ctx.tts->Call(sentence);
        if (result && result->IsSuccess() && !g_barge_in) {
            total_duration_ms += result->GetDurationMs();
            total_processing_ms += result->GetProcessingTimeMs();
            std::cout << getTimestamp() << " [TTS] 句" << sentence_count
                << ": \"" << sentence << "\" "
                << result->GetDurationMs() << "ms, "
                << "RTF=" << std::fixed << std::setprecision(3) << result->GetRTF() << "\n";
            auto audio_bytes = result->GetAudioData();
            if (!audio_bytes.empty()) {
                if (ctx.save_tts_audio) {
                    ctx.save_tts_audio(audio_bytes);
                }
                auto float_samples = pcm16BytesToFloat(audio_bytes);
                ctx.enqueue_playback(float_samples, ctx.tts_sample_rate);
            }
        }
    };

    // 网络断了时用户什么都听不到，会以为没被听见；还没开口就先说一句兜底，播完再返回
    auto handleLlmError = [&](const std::string& error, bool said_something) {
        if (ctx.on_llm_error) ctx.on_llm_error(error);
        if (said_something || ctx.llm_error_speech.empty() || g_barge_in || !g_running) return;
        synthesizeSentence(ctx.llm_error_speech);
        while (ctx.is_playing() && g_running && !g_barge_in) {
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
    };

#ifdef USE_MCP
    if (ctx.mcp_enabled) {
        {
            std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
            ctx.conversation_messages->push_back(spacemit_llm::ChatMessage::User(text));
            trimConversationHistory(ctx.conversation_messages);
        }

        const int MAX_TOOL_ROUNDS = 10;
        int round = 0;
        bool tools_ran = false;

        // 这一轮没说完就被打断或出错时，把已经说出口的部分记进对话。否则对话里留下一条没有回复的用户
        // 消息，下一句（比如“停下”）会被模型当成和它连在一起的请求，去执行已经取消的动作。
        auto recordUnfinishedRound = [&](const std::string& reason) {
            std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
            ctx.conversation_messages->push_back(spacemit_llm::ChatMessage::Assistant(
                full_response + "（" + reason + (tools_ran ? "" : "，没有执行") + "）"));
            trimConversationHistory(ctx.conversation_messages);
        };

        while (round++ < MAX_TOOL_ROUNDS && g_running && !g_barge_in) {
            const int round_first_sentence = sentence_count;
            std::cout << getTimestamp() << " [LLM] 第 " << round << " 轮...\n";
            std::cout << getTimestamp() << " [AI]: " << std::flush;

            std::string current_tools;
            std::vector<spacemit_llm::ChatMessage> current_messages;
            {
                std::lock_guard<std::mutex> lock(*ctx.tools_mutex);
                current_tools = *ctx.llm_tools_json;
            }
            {
                std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                current_messages = *ctx.conversation_messages;
            }

            auto result = ctx.llm->chat_stream(
                current_messages,
                [&](const std::string& chunk, bool is_done, const std::string& error) -> bool {
                    if (g_barge_in || !g_running) return false;
                    if (!error.empty()) {
                        std::cerr << "\n" << getTimestamp() << " [LLM错误] " << error << std::endl;
                        return false;
                    }
                    if (is_done) return true;

                    if (!chunk.empty()) {
                        std::cout << chunk << std::flush;
                        full_response += chunk;
                        if (ctx.on_llm_text) ctx.on_llm_text(chunk);
                        text_buffer.addText(chunk);

                        while (text_buffer.hasSentence() && !g_barge_in) {
                            std::string sentence = text_buffer.getNextSentence();
                            synthesizeSentence(sentence);
                        }
                    }
                    return true;
                },
                current_tools);

            std::cout << std::endl;

            if (result.cancelled && g_barge_in) {
                std::cout << getTimestamp() << " [LLM] 已因 barge-in 中断生成\n";
                recordUnfinishedRound("被用户打断");
                break;
            }
            if (!result.error.empty()) {
                recordUnfinishedRound("出错中断");
                handleLlmError(result.error, sentence_count > 0 || tools_ran);
                g_processing = false;
                return TurnStatus::kFailed;
            }

            if (result.HasToolCalls()) {
                std::cout << getTimestamp() << " [Tool Call] 检测到工具调用\n";

                try {
                    std::vector<PendingToolCall> pending_calls;
                    json valid_tool_calls;
                    if (!collectValidToolCalls(result.tool_calls_json,
                            &pending_calls, &valid_tool_calls)) {
                        std::cerr << getTimestamp() << " [MCP] 本轮工具调用全部无效，已忽略\n";
                        {
                            std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                            ctx.conversation_messages->push_back(
                                spacemit_llm::ChatMessage::Assistant(
                                    "工具调用参数格式错误，请重新提问。"));
                            trimConversationHistory(ctx.conversation_messages);
                        }
                        synthesizeSentence("工具调用参数格式错误，请重新提问。");
                        break;
                    }

                    {
                        std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                        ctx.conversation_messages->push_back(
                            spacemit_llm::ChatMessage::Assistant(
                                result.content,
                                valid_tool_calls.dump(),
                                result.reasoning_content));
                    }

                    if (ctx.on_tool_call) {
                        for (const auto& call : pending_calls) ctx.on_tool_call(call.name, call.args.dump());
                    }

                    bool spoke_before_tools = false;
                    bool interrupted = false;
                    for (const auto& call : pending_calls) {
                        auto speech = ctx.pre_tool_speech.find(call.name);
                        if (!interrupted && !spoke_before_tools && speech != ctx.pre_tool_speech.end()) {
                            std::cout << getTimestamp() << " [MCP] 先播报再调用: " << call.name << std::endl;
                            ToolSpeechHooks hooks;
                            hooks.speak = synthesizeSentence;
                            hooks.is_playing = ctx.is_playing;
                            hooks.interrupted = []() { return g_barge_in || !g_running; };
                            interrupted = !speakBeforeTool(&text_buffer,
                                sentence_count > round_first_sentence, speech->second, hooks);
                            spoke_before_tools = true;
                        }
                        // 每个 tool_call 都要有对应的 tool 消息，否则下一轮请求不合法。
                        if (interrupted) {
                            std::cout << getTimestamp() << " [MCP] 播报被打断，不调用: " << call.name << std::endl;
                            std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                            ctx.conversation_messages->push_back(
                                spacemit_llm::ChatMessage::Tool("用户打断了，没有执行。", call.id));
                            continue;
                        }

                        std::string server = ctx.mcp_manager->findServerForTool(call.name);
                        std::cout << getTimestamp() << " [MCP] 调用: " << call.name
                            << " @ " << server << " 参数: "
                            << call.args.dump() << std::endl;

                        auto tool_result = ctx.mcp_manager->callTool(call.name, call.args);
                        tools_ran = true;

                        std::string result_text;
                        if (tool_result.success && !tool_result.contents.empty()) {
                            result_text = tool_result.contents[0];
                        } else if (!tool_result.error.empty()) {
                            result_text = "错误: " + tool_result.error;
                        } else {
                            result_text = tool_result.rawResult.dump();
                        }

                        std::cout << getTimestamp() << " [MCP] 结果: " << result_text << std::endl;
                        if (ctx.on_tool_result) ctx.on_tool_result(call.name, result_text);

                        {
                            std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                            ctx.conversation_messages->push_back(
                                spacemit_llm::ChatMessage::Tool(result_text, call.id));
                        }
                    }
                    {
                        std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                        trimConversationHistory(ctx.conversation_messages);
                    }
                } catch (const std::exception& e) {
                    std::cerr << getTimestamp() << " [MCP] 工具调用解析错误: " << e.what() << std::endl;
                }

                full_response.clear();
                text_buffer.clear();
                continue;
            }

            {
                std::lock_guard<std::mutex> lock(*ctx.conversation_mutex);
                ctx.conversation_messages->push_back(
                    spacemit_llm::ChatMessage::Assistant(result.content));
            }

            if (!g_barge_in) {
                text_buffer.stop();
                std::string remaining = text_buffer.getNextSentence();
                if (!remaining.empty()) {
                    synthesizeSentence(remaining);
                }
            }
            break;
        }
    } else {
#else
    {
#endif  // USE_MCP
        std::cout << getTimestamp() << " [LLM] 开始生成...\n";
        std::cout << getTimestamp() << " [AI]: " << std::flush;

        std::vector<spacemit_llm::ChatMessage> msgs;
        msgs.push_back(spacemit_llm::ChatMessage::System(ctx.system_prompt));
        msgs.push_back(spacemit_llm::ChatMessage::User(text));

        auto result = ctx.llm->chat_stream(msgs,
            [&](const std::string& chunk, bool is_done, const std::string& error) -> bool {
                if (g_barge_in || !g_running) return false;
                if (!error.empty()) {
                    std::cerr << "\n" << getTimestamp() << " [LLM错误] " << error << std::endl;
                    return false;
                }
                if (is_done) return true;

                if (!chunk.empty()) {
                    std::cout << chunk << std::flush;
                    full_response += chunk;
                    if (ctx.on_llm_text) ctx.on_llm_text(chunk);
                    text_buffer.addText(chunk);

                    while (text_buffer.hasSentence() && !g_barge_in) {
                        std::string sentence = text_buffer.getNextSentence();
                        synthesizeSentence(sentence);
                    }
                }
                return true;
            });

        if (result.cancelled && g_barge_in) {
            std::cout << "\n" << getTimestamp() << " [LLM] 已因 barge-in 中断生成\n";
        } else if (!result.error.empty()) {
            std::cerr << "\n" << getTimestamp() << " [LLM错误] " << result.error << std::endl;
            handleLlmError(result.error, sentence_count > 0);
            g_processing = false;
            return TurnStatus::kFailed;
        }

        std::cout << std::endl;

        if (!g_barge_in) {
            text_buffer.stop();
            std::string remaining = text_buffer.getNextSentence();
            if (!remaining.empty()) {
                synthesizeSentence(remaining);
            }
        }
    }

    if (sentence_count > 0) {
        float avg_rtf = total_duration_ms > 0
            ? static_cast<float>(total_processing_ms) / total_duration_ms : 0.0f;
        std::cout << getTimestamp() << " [TTS] 流式合成完成 ("
            << sentence_count << " 句, "
            << "音频=" << std::fixed << std::setprecision(1) << (total_duration_ms / 1000.0f) << "s, "
            << "耗时=" << (total_processing_ms / 1000.0f) << "s, "
            << "RTF=" << std::setprecision(3) << avg_rtf << ")\n";
    }

    return finishTurn(ctx) ? TurnStatus::kInterrupted : TurnStatus::kCompleted;
}

TurnStatus speakText(VoicePipelineContext& ctx, const std::string& text) {
    std::cout << "\n" << getTimestamp() << " [播报]: " << text << "\n";
    // 按句合成：第一句合成完就开始播，后面的边播边合成（整段合成完再播，长句开口要多等几秒）。
    const auto parts = omni_agent::splitSpeech(text);
    int played = 0;
    int failed = 0;
    for (size_t i = 0; i < parts.size() && !g_barge_in && g_running; ++i) {
        auto result = ctx.tts->Call(parts[i]);
        if (g_barge_in || !g_running) break;
        if (!result || !result->IsSuccess()) {
            ++failed;
            std::cerr << getTimestamp() << " [TTS] 播报第 " << i + 1 << "/" << parts.size()
                << " 句合成失败: \"" << parts[i] << "\"\n";
            continue;
        }
        std::cout << getTimestamp() << " [TTS] 播报 " << i + 1 << "/" << parts.size() << " "
            << result->GetDurationMs() << "ms, RTF=" << std::fixed << std::setprecision(3) << result->GetRTF() << "\n";
        auto audio_bytes = result->GetAudioData();
        if (audio_bytes.empty()) {
            ++failed;
            continue;
        }
        if (ctx.save_tts_audio) {
            ctx.save_tts_audio(audio_bytes);
        }
        ctx.enqueue_playback(pcm16BytesToFloat(audio_bytes), ctx.tts_sample_rate);
        ++played;
    }
    if (finishTurn(ctx)) return TurnStatus::kInterrupted;
    // 有一句没合成出来就算失败：订阅方据此知道这段话没说全
    return played > 0 && failed == 0 ? TurnStatus::kCompleted : TurnStatus::kFailed;
}
