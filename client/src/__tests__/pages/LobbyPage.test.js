/**
 * Tests for LobbyPage - The entry point where players create or join game rooms
 * 
 * Game Flow Context:
 * - This is the first page players see after connecting
 * - Players can either CREATE a new game room or JOIN an existing one
 * - Creating a game makes you the room creator (host)
 * - Joining requires entering a 4-character room code
 */
import React from 'react';
import { renderWithContext, screen, fireEvent, waitFor } from '../../test-utils';
import LobbyPage from '../../pages/LobbyPage';
import { saveGameDraft } from '../../pages/seo/gameDraft';

describe('LobbyPage', () => {
    describe('Rendering', () => {
        it('renders the lobby page with title and options', () => {
            renderWithContext(<LobbyPage />);
            
            // Should show the game title
            expect(screen.getByRole('heading', { name: /^Sus Party$/i })).toBeInTheDocument();
            
            // Should show create and join options
            expect(screen.getByText(/Create New Game/i)).toBeInTheDocument();
            expect(screen.getByText(/Join Game/i)).toBeInTheDocument();
        });

        it('displays feature badges explaining the game', () => {
            renderWithContext(<LobbyPage />);
            
            // Should show key game features
            expect(screen.getByText(/Physical Tasks/i)).toBeInTheDocument();
            expect(screen.getByText(/Real-time/i)).toBeInTheDocument();
        });
    });

    describe('Creating a Game', () => {
        afterEach(() => window.history.replaceState(null, '', '/'));
        const onLaptop = () => {
            localStorage.removeItem('sus_party_laptop_hosted_v1');
            window.history.replaceState(null, '', '/play?mobile=false');
        };

        it('on a laptop, says first that everyone plays on a phone', () => {
            onLaptop();
            const { contextValue } = renderWithContext(<LobbyPage />);
            fireEvent.click(screen.getByText(/Create New Game/i));
            expect(screen.getByRole('dialog', { name: 'Everyone plays on a phone, you too' })).toBeInTheDocument();
            expect(contextValue.socket.emit).not.toHaveBeenCalledWith('create_game', expect.anything());

            // Hosting from a phone shows a code that opens /play there, and opens no room here.
            fireEvent.click(screen.getByRole('button', { name: /Host from my phone instead/ }));
            expect(screen.getByTestId('laptop-phone-qr').getAttribute('data-url')).toBe('http://localhost/play?from=laptop');
            expect(contextValue.socket.emit).not.toHaveBeenCalledWith('create_game', expect.anything());
            fireEvent.click(screen.getByRole('button', { name: /Back/ }));
            fireEvent.click(screen.getByRole('button', { name: 'Close' }));
            expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

            fireEvent.click(screen.getByText(/Create New Game/i));
            fireEvent.click(screen.getByRole('button', { name: /Set up on this laptop/ }));
            expect(contextValue.socket.emit).toHaveBeenCalledWith('create_game', expect.anything());
        });

        it('never stops a phone with the laptop note', () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            fireEvent.click(screen.getByText(/Create New Game/i));
            expect(screen.queryByRole('dialog', { name: 'Everyone plays on a phone, you too' })).not.toBeInTheDocument();
            expect(contextValue.socket.emit).toHaveBeenCalledWith('create_game', expect.anything());
        });

        it('skips the phone note on a laptop that has hosted before', () => {
            onLaptop();
            const hosted = jest.spyOn(window.localStorage, 'getItem').mockImplementation(key => (key === 'sus_party_laptop_hosted_v1' ? '1' : null));
            const { contextValue } = renderWithContext(<LobbyPage />);
            fireEvent.click(screen.getByText(/Create New Game/i));
            hosted.mockRestore();
            expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
            expect(contextValue.socket.emit).toHaveBeenCalledWith('create_game', expect.anything());
        });

        it('emits create_game event when create button is clicked', () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            
            const createButton = screen.getByText(/Create New Game/i);
            fireEvent.click(createButton);
            
            expect(contextValue.socket.emit).toHaveBeenCalledWith('create_game', {
                acquisition: expect.objectContaining({ source: expect.any(String), landing_page: expect.any(String) }),
            });
        });

        it('shows loading state while creating', async () => {
            renderWithContext(<LobbyPage />);
            
            const createButton = screen.getByText(/Create New Game/i);
            fireEvent.click(createButton);
            
            // Button should show loading state or be in loading mode
            await waitFor(() => {
                expect(screen.queryByText(/Creating Room.../i)).toBeInTheDocument();
            });
        });
    });

    describe('Joining a Game', () => {
        it('shows room code input field', () => {
            renderWithContext(<LobbyPage />);
            
            // Input should be present with placeholder XXXX
            expect(screen.getByPlaceholderText('XXXX')).toBeInTheDocument();
        });

        it('emits join_game event with room code when submitted', () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            
            // Enter room code
            const input = screen.getByPlaceholderText('XXXX');
            fireEvent.change(input, { target: { value: 'ABCD' } });
            
            // Submit the form - find the Join Game button
            const joinButton = screen.getByRole('button', { name: /Join Game/i });
            fireEvent.click(joinButton);
            
            expect(contextValue.socket.emit).toHaveBeenCalledWith('join_game', expect.objectContaining({ 
                room_code: 'ABCD' 
            }));
        });

        it('tells phones not to autocorrect, capitalize words or suggest codes in the room code box', () => {
            renderWithContext(<LobbyPage />);
            const input = screen.getByPlaceholderText('XXXX');
            expect(input).toHaveAttribute('autocorrect', 'off');
            expect(input).toHaveAttribute('autocomplete', 'off');
            expect(input).toHaveAttribute('autocapitalize', 'characters');
            expect(input).toHaveAttribute('spellcheck', 'false');
            expect(input).toHaveAttribute('enterkeyhint', 'go');
        });

        it('drops spaces and dashes a keyboard adds to the code', () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            fireEvent.change(screen.getByPlaceholderText('XXXX'), { target: { value: ' he-ar ' } });
            fireEvent.click(screen.getByRole('button', { name: /Join Game/i }));
            expect(contextValue.socket.emit).toHaveBeenCalledWith('join_game', expect.objectContaining({ room_code: 'HEAR' }));
        });

        it('converts room code to uppercase automatically', () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            
            const input = screen.getByPlaceholderText('XXXX');
            fireEvent.change(input, { target: { value: 'abcd' } });
            
            const joinButton = screen.getByRole('button', { name: /Join Game/i });
            fireEvent.click(joinButton);
            
            expect(contextValue.socket.emit).toHaveBeenCalledWith('join_game', expect.objectContaining({ 
                room_code: 'ABCD' 
            }));
        });
    });

    describe('Error Handling', () => {
        it('displays error message when socket emits error', async () => {
            const { contextValue } = renderWithContext(<LobbyPage />);
            
            // Simulate socket error event
            const errorHandler = contextValue.socket.on.mock.calls.find(
                call => call[0] === 'error'
            )?.[1];
            
            if (errorHandler) {
                errorHandler({ message: 'Room not found' });
                
                await waitFor(() => {
                    expect(screen.getByText(/Room not found/i)).toBeInTheDocument();
                });
            }
        });
    });

    describe('Arriving from the task generator', () => {
        const tasks = Array.from({ length: 24 }, (_, index) => ({ task: `Task ${index}`, location: 'Kitchen' }));
        let items;

        beforeEach(() => {
            items = new Map();
            sessionStorage.getItem.mockImplementation(key => (items.has(key) ? items.get(key) : null));
            sessionStorage.setItem.mockImplementation((key, value) => items.set(key, String(value)));
            sessionStorage.removeItem.mockImplementation(key => items.delete(key));
            saveGameDraft({ name: 'House tasks', playerCount: 8, locations: ['Kitchen', 'Hallway'], tasks,
                recommendations: { intruderCount: 1, meetingSeconds: 90, taskGoalPerCrewmate: 5 } });
        });

        afterEach(() => {
            window.history.replaceState(null, '', '/');
            sessionStorage.getItem.mockReset();
            sessionStorage.setItem.mockReset();
            sessionStorage.removeItem.mockReset();
        });

        const createCalls = socket => socket.emit.mock.calls.filter(([event]) => event === 'create_game');

        it('creates the room straight away, without the tutorial prompt', () => {
            window.history.replaceState(null, '', '/play?setup=generated');
            const { contextValue } = renderWithContext(<LobbyPage />);
            expect(createCalls(contextValue.socket)).toHaveLength(1);
            expect(screen.getByText(/Creating Room/i)).toBeInTheDocument();
            expect(screen.queryByRole('heading', { name: 'Try the tutorial first' })).not.toBeInTheDocument();
        });

        it('does not open a second room for the same pack after the host leaves', () => {
            window.history.replaceState(null, '', '/play?setup=generated');
            const first = renderWithContext(<LobbyPage />);
            first.unmount();
            const { contextValue } = renderWithContext(<LobbyPage />);
            expect(createCalls(contextValue.socket)).toHaveLength(0);
            expect(screen.getByText(/Create New Game/i)).toBeInTheDocument();
        });

        it('leaves a plain visit to /play alone', () => {
            window.history.replaceState(null, '', '/play');
            const { contextValue } = renderWithContext(<LobbyPage />);
            expect(createCalls(contextValue.socket)).toHaveLength(0);
        });
    });
});
